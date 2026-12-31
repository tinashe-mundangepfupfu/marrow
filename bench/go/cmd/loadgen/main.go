// Command loadgen changes CronJobs at a fixed rate and measures from outside when the operator has
// caught up: when the status of the object reports the changed generation as Ready. It knows nothing
// about the operator, so it treats every implementation alike.
//
//	loadgen seed     create the objects, before the operator runs
//	loadgen wait     wait until every object is Ready
//	loadgen update   change the spec of objects at -rate for -secs
//	loadgen churn    the same, and replace as many objects by new ones
//	loadgen clean    remove every object, also without a running operator
//
// It prints one JSON object with times in seconds.
package main

import (
	"context"
	"encoding/json"
	"flag"
	"fmt"
	"os"
	"sort"
	"sync"
	"time"

	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/apis/meta/v1/unstructured"
	"k8s.io/apimachinery/pkg/runtime/schema"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/dynamic"
	"k8s.io/client-go/kubernetes"
	"k8s.io/client-go/tools/clientcmd"
)

var cronJobs = schema.GroupVersionResource{Group: "batch.example.io", Version: "v1", Resource: "cronjobs"}

// seen is the newest state of an object that the operator has reported.
type seen struct {
	generation int64
	at         time.Time
}

type change struct {
	generation int64
	sent       time.Time
}

// tracker matches changes with the status that answers them. Either can arrive first.
type tracker struct {
	mu        sync.Mutex
	reported  map[string]seen
	pending   map[string][]change
	deleting  map[string]time.Time
	latencies []float64
	deletes   []float64
}

func (t *tracker) report(name string, generation int64, at time.Time) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if old, ok := t.reported[name]; ok && old.generation >= generation {
		return
	}
	t.reported[name] = seen{generation, at}
	var rest []change
	for _, c := range t.pending[name] {
		if c.generation <= generation {
			t.latencies = append(t.latencies, at.Sub(c.sent).Seconds())
		} else {
			rest = append(rest, c)
		}
	}
	t.pending[name] = rest
}

func (t *tracker) changed(name string, generation int64, sent time.Time) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if s, ok := t.reported[name]; ok && s.generation >= generation {
		t.latencies = append(t.latencies, s.at.Sub(sent).Seconds())
		return
	}
	t.pending[name] = append(t.pending[name], change{generation, sent})
}

func (t *tracker) gone(name string, at time.Time) {
	t.mu.Lock()
	defer t.mu.Unlock()
	if sent, ok := t.deleting[name]; ok {
		t.deletes = append(t.deletes, at.Sub(sent).Seconds())
		delete(t.deleting, name)
	}
	delete(t.reported, name)
	delete(t.pending, name)
}

func (t *tracker) open() (n int) {
	t.mu.Lock()
	defer t.mu.Unlock()
	for _, c := range t.pending {
		n += len(c)
	}
	return n + len(t.deleting)
}

func readyGeneration(obj *unstructured.Unstructured) (int64, bool) {
	conditions, _, _ := unstructured.NestedSlice(obj.Object, "status", "conditions")
	for _, raw := range conditions {
		c, ok := raw.(map[string]any)
		if ok && c["type"] == "Ready" && c["status"] == "True" {
			generation, found, _ := unstructured.NestedInt64(obj.Object, "status", "observedGeneration")
			return generation, found
		}
	}
	return 0, false
}

type load struct {
	ns     string
	jobs   int
	dyn    dynamic.Interface
	kube   kubernetes.Interface
	track  *tracker
	errMu  sync.Mutex
	errors map[string]int
}

func (l *load) failed(what string, err error) {
	l.errMu.Lock()
	defer l.errMu.Unlock()
	l.errors[what+": "+string(apierrors.ReasonForError(err))]++
}

// follow keeps a watch on the CronJobs open until ctx ends. A dropped watch starts over with a list, so
// nothing is missed, only seen later.
func (l *load) follow(ctx context.Context, started chan<- struct{}) {
	api := l.dyn.Resource(cronJobs).Namespace(l.ns)
	for first := true; ctx.Err() == nil; first = false {
		list, err := api.List(ctx, metav1.ListOptions{})
		if err != nil {
			time.Sleep(200 * time.Millisecond)
			continue
		}
		now := time.Now()
		for i := range list.Items {
			if generation, ok := readyGeneration(&list.Items[i]); ok {
				l.track.report(list.Items[i].GetName(), generation, now)
			}
		}
		w, err := api.Watch(ctx, metav1.ListOptions{ResourceVersion: list.GetResourceVersion()})
		if err != nil {
			continue
		}
		if first {
			close(started)
		}
		for event := range w.ResultChan() {
			obj, ok := event.Object.(*unstructured.Unstructured)
			if !ok {
				break
			}
			if event.Type == "DELETED" {
				l.track.gone(obj.GetName(), time.Now())
			} else if generation, ok := readyGeneration(obj); ok {
				l.track.report(obj.GetName(), generation, time.Now())
			}
		}
		w.Stop()
	}
}

// create makes a CronJob that never becomes due during a run, and the Jobs it owns. They are
// suspended, so they start no pods that would compete with the operator.
func (l *load) create(ctx context.Context, name string) error {
	month := (int(time.Now().UTC().Month())+5)%12 + 1
	sent := time.Now()
	obj, err := l.dyn.Resource(cronJobs).Namespace(l.ns).Create(ctx, &unstructured.Unstructured{Object: map[string]any{
		"apiVersion": "batch.example.io/v1", "kind": "CronJob",
		"metadata": map[string]any{"name": name},
		"spec":     map[string]any{"schedule": fmt.Sprintf("0 0 1 %d *", month), "startingDeadlineSeconds": int64(60)},
	}}, metav1.CreateOptions{})
	if err != nil {
		return err
	}
	l.track.changed(name, obj.GetGeneration(), sent)
	yes := true
	for i := range l.jobs {
		_, err := l.kube.BatchV1().Jobs(l.ns).Create(ctx, &batchv1.Job{
			ObjectMeta: metav1.ObjectMeta{
				Name: fmt.Sprintf("%s-%d", name, i), Labels: map[string]string{"cronjob": name},
				OwnerReferences: []metav1.OwnerReference{{
					APIVersion: "batch.example.io/v1", Kind: "CronJob", Name: name, UID: obj.GetUID(), Controller: &yes,
				}},
			},
			Spec: batchv1.JobSpec{Suspend: &yes, Template: corev1.PodTemplateSpec{Spec: corev1.PodSpec{
				RestartPolicy: corev1.RestartPolicyNever,
				Containers:    []corev1.Container{{Name: "job", Image: "busybox"}},
			}}},
		}, metav1.CreateOptions{})
		if err != nil {
			return err
		}
	}
	return nil
}

func (l *load) update(ctx context.Context, name string, value int) {
	sent := time.Now()
	obj, err := l.dyn.Resource(cronJobs).Namespace(l.ns).Patch(ctx, name, types.MergePatchType,
		fmt.Appendf(nil, `{"spec":{"startingDeadlineSeconds":%d}}`, value), metav1.PatchOptions{})
	if err != nil {
		l.failed("update", err)
		return
	}
	l.track.changed(name, obj.GetGeneration(), sent)
}

func (l *load) remove(ctx context.Context, name string) {
	l.track.mu.Lock()
	l.track.deleting[name] = time.Now()
	l.track.mu.Unlock()
	if err := l.dyn.Resource(cronJobs).Namespace(l.ns).Delete(ctx, name, metav1.DeleteOptions{}); err != nil {
		l.failed("delete", err)
		l.track.gone(name, time.Now())
	}
}

func summary(values []float64) map[string]float64 {
	if len(values) == 0 {
		return nil
	}
	sort.Float64s(values)
	at := func(q float64) float64 { return values[min(len(values)-1, int(q*float64(len(values))))] }
	return map[string]float64{"count": float64(len(values)), "p50": at(0.5), "p90": at(0.9), "p99": at(0.99), "max": values[len(values)-1]}
}

func names(ctx context.Context, l *load) []string {
	list, err := l.dyn.Resource(cronJobs).Namespace(l.ns).List(ctx, metav1.ListOptions{})
	check(err)
	var out []string
	for i := range list.Items {
		if list.Items[i].GetDeletionTimestamp() == nil {
			out = append(out, list.Items[i].GetName())
		}
	}
	sort.Strings(out)
	return out
}

func check(err error) {
	if err != nil {
		fmt.Fprintln(os.Stderr, "loadgen:", err)
		os.Exit(1)
	}
}

func main() {
	if len(os.Args) < 2 {
		check(fmt.Errorf("usage: loadgen seed|wait|update|churn|clean [flags]"))
	}
	phase := os.Args[1]
	flags := flag.NewFlagSet(phase, flag.ExitOnError)
	kubeconfig := flags.String("kubeconfig", os.Getenv("KUBECONFIG"), "")
	ns := flags.String("ns", "", "namespace of the CronJobs")
	objects := flags.Int("objects", 1000, "CronJobs that seed creates")
	jobs := flags.Int("jobs", 2, "Jobs that each CronJob owns")
	rate := flags.Float64("rate", 50, "changes per second")
	secs := flags.Float64("secs", 30, "how long to change objects")
	drain := flags.Float64("drain", 60, "how long to wait for the operator afterwards")
	check(flags.Parse(os.Args[2:]))

	config, err := clientcmd.BuildConfigFromFlags("", *kubeconfig)
	check(err)
	config.QPS = -1 // The rate is this program's business.
	dyn, err := dynamic.NewForConfig(config)
	check(err)
	kube, err := kubernetes.NewForConfig(config)
	check(err)
	l := &load{ns: *ns, jobs: *jobs, dyn: dyn, kube: kube, errors: map[string]int{}, track: &tracker{
		reported: map[string]seen{}, pending: map[string][]change{}, deleting: map[string]time.Time{},
	}}
	ctx, cancel := context.WithCancel(context.Background())
	defer cancel()
	out := map[string]any{"phase": phase, "start": float64(time.Now().UnixMilli()) / 1000}

	// parallel runs work(0..n) with a limit, because one API call at a time would limit the rate.
	parallel := func(n int, pace time.Duration, work func(i int)) {
		slots := make(chan struct{}, 64)
		var all sync.WaitGroup
		begin := time.Now()
		for i := range n {
			time.Sleep(time.Until(begin.Add(time.Duration(i) * pace)))
			slots <- struct{}{}
			all.Go(func() { work(i); <-slots })
		}
		all.Wait()
	}

	switch phase {
	case "seed":
		parallel(*objects, 0, func(i int) {
			if err := l.create(ctx, fmt.Sprintf("cj-%06d", i)); err != nil {
				l.failed("create", err)
			}
		})
	case "clean":
		api := l.dyn.Resource(cronJobs).Namespace(l.ns)
		list, err := api.List(ctx, metav1.ListOptions{})
		check(err)
		parallel(len(list.Items), 0, func(i int) {
			name := list.Items[i].GetName()
			_, _ = api.Patch(ctx, name, types.MergePatchType, []byte(`{"metadata":{"finalizers":null}}`), metav1.PatchOptions{})
			if err := api.Delete(ctx, name, metav1.DeleteOptions{}); err != nil && !apierrors.IsNotFound(err) {
				l.failed("delete", err)
			}
		})
		background := metav1.DeletePropagationBackground
		check(l.kube.BatchV1().Jobs(l.ns).DeleteCollection(ctx, metav1.DeleteOptions{PropagationPolicy: &background}, metav1.ListOptions{}))
	case "wait":
		started := make(chan struct{})
		want := names(ctx, l)
		go l.follow(ctx, started)
		<-started
		deadline := time.Now().Add(time.Duration(*drain * float64(time.Second)))
		for {
			l.track.mu.Lock()
			missing := 0
			for _, name := range want {
				if _, ok := l.track.reported[name]; !ok {
					missing++
				}
			}
			l.track.mu.Unlock()
			out["missing"] = missing
			if missing == 0 || time.Now().After(deadline) {
				break
			}
			time.Sleep(10 * time.Millisecond)
		}
		out["objects"] = len(want)
	case "update", "churn":
		live := names(ctx, l)
		if len(live) == 0 {
			check(fmt.Errorf("no CronJobs in %s, run seed first", *ns))
		}
		started := make(chan struct{})
		go l.follow(ctx, started)
		<-started
		stamp := int(time.Now().Unix() % 1_000_000_000)
		steps := int(*rate * *secs)
		begin := time.Now()
		var liveMu sync.Mutex
		parallel(steps, time.Duration(float64(time.Second) / *rate), func(i int) {
			if phase == "churn" && i%2 == 0 {
				name := fmt.Sprintf("cj-%d-%06d", stamp, i)
				if err := l.create(ctx, name); err != nil {
					l.failed("create", err)
					return
				}
				liveMu.Lock()
				oldest := live[0]
				live = append(live[1:], name)
				liveMu.Unlock()
				l.remove(ctx, oldest)
				return
			}
			liveMu.Lock()
			name := live[i%len(live)]
			liveMu.Unlock()
			l.update(ctx, name, 61+(stamp+i)%1_000_000)
		})
		out["rate"] = *rate
		out["rate_reached"] = float64(steps) / time.Since(begin).Seconds()
		written := time.Now()
		out["backlog_at_end"] = l.track.open()
		for l.track.open() > 0 && time.Since(written).Seconds() < *drain {
			time.Sleep(10 * time.Millisecond)
		}
		out["drain_secs"] = time.Since(written).Seconds()
		out["never_done"] = l.track.open()
	default:
		check(fmt.Errorf("unknown phase %q", phase))
	}
	out["end"] = float64(time.Now().UnixMilli()) / 1000
	l.track.mu.Lock()
	out["latency"] = summary(l.track.latencies)
	out["delete_latency"] = summary(l.track.deletes)
	l.track.mu.Unlock()
	out["errors"] = l.errors
	check(json.NewEncoder(os.Stdout).Encode(out))
}
