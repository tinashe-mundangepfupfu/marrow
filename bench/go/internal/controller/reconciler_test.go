package controller

import (
	"context"
	"testing"
	"time"

	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/apimachinery/pkg/types"
	"k8s.io/client-go/tools/events"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/client/fake"
	"sigs.k8s.io/controller-runtime/pkg/client/interceptor"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"

	cronjobv1 "example.io/cronjob-operator/api/v1"
)

type fakeClock struct {
	now time.Time
}

func (f *fakeClock) Now() time.Time {
	return f.now
}

func (f *fakeClock) Set(t time.Time) {
	f.now = t.UTC()
}

func newTestScheme(t *testing.T) *runtime.Scheme {
	t.Helper()
	s := runtime.NewScheme()
	if err := corev1.AddToScheme(s); err != nil {
		t.Fatalf("add corev1 scheme: %v", err)
	}
	if err := batchv1.AddToScheme(s); err != nil {
		t.Fatalf("add batchv1 scheme: %v", err)
	}
	if err := cronjobv1.AddToScheme(s); err != nil {
		t.Fatalf("add cronjobv1 scheme: %v", err)
	}
	return s
}

func int32Ptr(v int32) *int32 { return &v }
func int64Ptr(v int64) *int64 { return &v }

func newCronJob(ns, name, schedule string, created time.Time) *cronjobv1.CronJob {
	return &cronjobv1.CronJob{
		ObjectMeta: metav1.ObjectMeta{
			Name:              name,
			Namespace:         ns,
			UID:               types.UID("uid-" + name),
			Generation:        1,
			CreationTimestamp: metav1.NewTime(created.UTC()),
		},
		Spec: cronjobv1.CronJobSpec{
			Schedule:          schedule,
			ConcurrencyPolicy: cronjobv1.AllowPolicy,
			JobImage:          "busybox:1.36",
			JobCommand:        []string{"/bin/sh", "-c", "echo hello"},
		},
	}
}

func newOwnedJob(owner *cronjobv1.CronJob, tick time.Time, state jobState, completion *time.Time) *batchv1.Job {
	isController := true
	blockOwnerDeletion := true
	job := &batchv1.Job{
		ObjectMeta: metav1.ObjectMeta{
			Name:      JobNameForTick(owner.Name, tick),
			Namespace: owner.Namespace,
			Labels: map[string]string{
				CronJobLabel: owner.Name,
			},
			Annotations: map[string]string{
				ScheduledAtAnnotation: tick.UTC().Format(time.RFC3339),
			},
			CreationTimestamp: metav1.NewTime(tick.UTC()),
			OwnerReferences: []metav1.OwnerReference{
				{
					APIVersion:         cronjobv1.GroupVersion.String(),
					Kind:               "CronJob",
					Name:               owner.Name,
					UID:                owner.UID,
					Controller:         &isController,
					BlockOwnerDeletion: &blockOwnerDeletion,
				},
			},
		},
	}
	switch state {
	case jobStateSucceeded:
		job.Status.Succeeded = 1
		job.Status.Conditions = []batchv1.JobCondition{
			{Type: batchv1.JobComplete, Status: corev1.ConditionTrue},
		}
		if completion != nil {
			ct := metav1.NewTime(completion.UTC())
			job.Status.CompletionTime = &ct
		}
	case jobStateFailed:
		job.Status.Failed = 1
		job.Status.Conditions = []batchv1.JobCondition{
			{Type: batchv1.JobFailed, Status: corev1.ConditionTrue},
		}
	default:
		job.Status.Active = 1
	}
	return job
}

func reconcileOnce(t *testing.T, r *CronJobReconciler, ns, name string) ctrl.Result {
	t.Helper()
	res, err := r.Reconcile(context.Background(), ctrl.Request{
		NamespacedName: types.NamespacedName{Namespace: ns, Name: name},
	})
	if err != nil {
		t.Fatalf("Reconcile(%s/%s) unexpected error: %v", ns, name, err)
	}
	return res
}

func TestReconcile_AllowPolicyAndIdempotency(t *testing.T) {
	s := newTestScheme(t)
	base := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	clk := &fakeClock{now: base}

	cj := newCronJob("bench", "every-min", "* * * * *", base)

	var statusWrites int
	cl := fake.NewClientBuilder().
		WithIndex(&batchv1.Job{}, JobOwnerKey, JobOwner).
		WithScheme(s).
		WithStatusSubresource(&cronjobv1.CronJob{}).
		WithObjects(cj).
		WithInterceptorFuncs(interceptor.Funcs{
			SubResourceUpdate: func(ctx context.Context, c client.Client, subResourceName string, obj client.Object, opts ...client.SubResourceUpdateOption) error {
				if subResourceName == "status" {
					statusWrites++
				}
				return c.Status().Update(ctx, obj, opts...)
			},
		}).
		Build()

	rec := events.NewFakeRecorder(16)
	r := &CronJobReconciler{
		Client:         cl,
		Scheme:         s,
		Recorder:       rec,
		Clock:          clk,
		ResyncInterval: 2 * time.Second,
	}

	// Pass 1: attaches the finalizer, creates the Job for the 12:00:00Z tick and updates the status. A change
	// of metadata alone brings no second reconcile.
	reconcileOnce(t, r, "bench", "every-min")
	var fetched cronjobv1.CronJob
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: "bench", Name: "every-min"}, &fetched); err != nil {
		t.Fatalf("get cronjob: %v", err)
	}
	if !controllerutil.ContainsFinalizer(&fetched, FinalizerName) {
		t.Fatalf("expected finalizer %q to be attached", FinalizerName)
	}
	if statusWrites != 1 {
		t.Fatalf("expected 1 status write in the first reconcile, got %d", statusWrites)
	}

	// Pass 2: finds nothing to do.
	reconcileOnce(t, r, "bench", "every-min")
	if statusWrites != 1 {
		t.Fatalf("expected 1 status write after first schedule, got %d", statusWrites)
	}

	var jobs batchv1.JobList
	if err := cl.List(context.Background(), &jobs, client.InNamespace("bench")); err != nil {
		t.Fatalf("list jobs: %v", err)
	}
	if len(jobs.Items) != 1 {
		t.Fatalf("expected 1 job, got %d", len(jobs.Items))
	}
	job0 := jobs.Items[0]
	expectedName0 := JobNameForTick("every-min", base)
	if job0.Name != expectedName0 {
		t.Fatalf("expected job name %q, got %q", expectedName0, job0.Name)
	}
	if job0.Annotations[ScheduledAtAnnotation] != base.Format(time.RFC3339) {
		t.Fatalf("expected annotation %q, got %q", base.Format(time.RFC3339), job0.Annotations[ScheduledAtAnnotation])
	}
	if job0.Labels[CronJobLabel] != "every-min" {
		t.Fatalf("expected cronjob label %q, got %q", "every-min", job0.Labels[CronJobLabel])
	}
	if !metav1.IsControlledBy(&job0, &fetched) {
		t.Fatalf("expected job to have controller OwnerReference pointing to CronJob")
	}
	if job0.Spec.Template.Spec.RestartPolicy != corev1.RestartPolicyOnFailure {
		t.Fatalf("expected RestartPolicy OnFailure, got %q", job0.Spec.Template.Spec.RestartPolicy)
	}
	if len(job0.Spec.Template.Spec.Containers) != 1 || job0.Spec.Template.Spec.Containers[0].Image != "busybox:1.36" {
		t.Fatalf("unexpected container spec: %+v", job0.Spec.Template.Spec.Containers)
	}

	// Pass 3: no-op reconcile at 12:00:10Z must perform ZERO status writes.
	clk.Set(base.Add(10 * time.Second))
	reconcileOnce(t, r, "bench", "every-min")
	if statusWrites != 1 {
		t.Fatalf("expected no-op diff skip (still 1 status write), got %d", statusWrites)
	}

	// Pass 4: next minute tick 12:01:00Z creates second concurrent Job under Allow policy.
	tick1 := base.Add(time.Minute)
	clk.Set(tick1)
	reconcileOnce(t, r, "bench", "every-min")

	if err := cl.List(context.Background(), &jobs, client.InNamespace("bench")); err != nil {
		t.Fatalf("list jobs: %v", err)
	}
	if len(jobs.Items) != 2 {
		t.Fatalf("expected 2 concurrent jobs under Allow policy, got %d", len(jobs.Items))
	}
	if err := cl.Get(context.Background(), types.NamespacedName{Namespace: "bench", Name: "every-min"}, &fetched); err != nil {
		t.Fatalf("get cronjob: %v", err)
	}
	if len(fetched.Status.ActiveJobs) != 2 {
		t.Fatalf("expected 2 activeJobs in status, got %v", fetched.Status.ActiveJobs)
	}
	if fetched.Status.ObservedGeneration != 1 {
		t.Fatalf("expected observedGeneration=1, got %d", fetched.Status.ObservedGeneration)
	}
	if len(fetched.Status.Conditions) != 1 || fetched.Status.Conditions[0].Status != metav1.ConditionTrue || fetched.Status.Conditions[0].Reason != "Synced" {
		t.Fatalf("unexpected conditions: %+v", fetched.Status.Conditions)
	}
}

func TestReconcile_ForbidPolicy(t *testing.T) {
	s := newTestScheme(t)
	base := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	clk := &fakeClock{now: base}

	cj := newCronJob("bench", "forbid-cj", "* * * * *", base)
	cj.Spec.ConcurrencyPolicy = cronjobv1.ForbidPolicy
	cj.Finalizers = []string{FinalizerName}

	cl := fake.NewClientBuilder().
		WithIndex(&batchv1.Job{}, JobOwnerKey, JobOwner).
		WithScheme(s).
		WithStatusSubresource(&cronjobv1.CronJob{}).
		WithObjects(cj).
		Build()

	r := &CronJobReconciler{
		Client:   cl,
		Scheme:   s,
		Recorder: events.NewFakeRecorder(16),
		Clock:    clk,
	}

	// First tick creates Job 0.
	reconcileOnce(t, r, "bench", "forbid-cj")
	var jobs batchv1.JobList
	_ = cl.List(context.Background(), &jobs, client.InNamespace("bench"))
	if len(jobs.Items) != 1 {
		t.Fatalf("expected 1 job after first tick, got %d", len(jobs.Items))
	}

	// Second tick while Job 0 is still active must NOT create a second Job.
	clk.Set(base.Add(time.Minute))
	reconcileOnce(t, r, "bench", "forbid-cj")
	_ = cl.List(context.Background(), &jobs, client.InNamespace("bench"))
	if len(jobs.Items) != 1 {
		t.Fatalf("expected Forbid policy to keep 1 job while active, got %d", len(jobs.Items))
	}

	// Mark Job 0 succeeded; third tick should create Job 2.
	job0 := jobs.Items[0]
	comp := base.Add(90 * time.Second)
	job0.Status.Active = 0
	job0.Status.Succeeded = 1
	job0.Status.CompletionTime = &metav1.Time{Time: comp}
	job0.Status.Conditions = []batchv1.JobCondition{{Type: batchv1.JobComplete, Status: corev1.ConditionTrue}}
	if err := cl.Status().Update(context.Background(), &job0); err != nil {
		t.Fatalf("update job status: %v", err)
	}

	clk.Set(base.Add(2 * time.Minute))
	reconcileOnce(t, r, "bench", "forbid-cj")
	_ = cl.List(context.Background(), &jobs, client.InNamespace("bench"))
	if len(jobs.Items) != 2 {
		t.Fatalf("expected new job after previous finished, got %d", len(jobs.Items))
	}
}

func TestReconcile_ReplacePolicy(t *testing.T) {
	s := newTestScheme(t)
	base := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	clk := &fakeClock{now: base}

	cj := newCronJob("bench", "replace-cj", "* * * * *", base)
	cj.Spec.ConcurrencyPolicy = cronjobv1.ReplacePolicy
	cj.Finalizers = []string{FinalizerName}

	cl := fake.NewClientBuilder().
		WithIndex(&batchv1.Job{}, JobOwnerKey, JobOwner).
		WithScheme(s).
		WithStatusSubresource(&cronjobv1.CronJob{}).
		WithObjects(cj).
		Build()

	r := &CronJobReconciler{
		Client:   cl,
		Scheme:   s,
		Recorder: events.NewFakeRecorder(16),
		Clock:    clk,
	}

	// Tick 0 creates first Job.
	reconcileOnce(t, r, "bench", "replace-cj")
	// Tick 1 replaces active Job with a new one.
	tick1 := base.Add(time.Minute)
	clk.Set(tick1)
	reconcileOnce(t, r, "bench", "replace-cj")

	var jobs batchv1.JobList
	_ = cl.List(context.Background(), &jobs, client.InNamespace("bench"))
	if len(jobs.Items) != 1 {
		t.Fatalf("expected 1 job after Replace, got %d", len(jobs.Items))
	}
	wantName := JobNameForTick("replace-cj", tick1)
	if jobs.Items[0].Name != wantName {
		t.Fatalf("expected replacement job %q, got %q", wantName, jobs.Items[0].Name)
	}
}

func TestReconcile_HistoryLimits(t *testing.T) {
	s := newTestScheme(t)
	base := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	clk := &fakeClock{now: base.Add(5 * time.Minute)}

	cj := newCronJob("bench", "hist-cj", "@hourly", base)
	cj.Spec.SuccessfulJobsHistoryLimit = int32Ptr(2)
	cj.Spec.FailedJobsHistoryLimit = int32Ptr(1)
	cj.Finalizers = []string{FinalizerName}
	lastSched := metav1.NewTime(base.Add(5 * time.Minute))
	cj.Status.LastScheduleTime = &lastSched

	t1 := base.Add(1 * time.Minute)
	t2 := base.Add(2 * time.Minute)
	t3 := base.Add(3 * time.Minute)
	t4 := base.Add(4 * time.Minute)
	c1 := t1.Add(10 * time.Second)
	c2 := t2.Add(10 * time.Second)
	c3 := t3.Add(10 * time.Second)

	objs := []client.Object{
		cj,
		newOwnedJob(cj, t1, jobStateSucceeded, &c1),
		newOwnedJob(cj, t2, jobStateSucceeded, &c2),
		newOwnedJob(cj, t3, jobStateSucceeded, &c3),
		newOwnedJob(cj, t1.Add(5*time.Second), jobStateFailed, nil),
		newOwnedJob(cj, t4, jobStateFailed, nil),
	}

	cl := fake.NewClientBuilder().
		WithIndex(&batchv1.Job{}, JobOwnerKey, JobOwner).
		WithScheme(s).
		WithStatusSubresource(&cronjobv1.CronJob{}).
		WithObjects(objs...).
		Build()

	r := &CronJobReconciler{
		Client:   cl,
		Scheme:   s,
		Recorder: events.NewFakeRecorder(16),
		Clock:    clk,
	}

	reconcileOnce(t, r, "bench", "hist-cj")

	var jobs batchv1.JobList
	_ = cl.List(context.Background(), &jobs, client.InNamespace("bench"))
	if len(jobs.Items) != 3 {
		t.Fatalf("expected 2 succeeded + 1 failed = 3 jobs retained, got %d", len(jobs.Items))
	}

	remaining := map[string]bool{}
	for _, j := range jobs.Items {
		remaining[j.Name] = true
	}
	if remaining[JobNameForTick("hist-cj", t1)] {
		t.Fatalf("expected oldest succeeded job %s to be pruned", JobNameForTick("hist-cj", t1))
	}
	if !remaining[JobNameForTick("hist-cj", t2)] || !remaining[JobNameForTick("hist-cj", t3)] {
		t.Fatalf("expected newest 2 succeeded jobs to be retained, got %v", remaining)
	}
	if remaining[JobNameForTick("hist-cj", t1.Add(5*time.Second))] {
		t.Fatalf("expected oldest failed job to be pruned")
	}
	if !remaining[JobNameForTick("hist-cj", t4)] {
		t.Fatalf("expected newest failed job to be retained")
	}

	var fetched cronjobv1.CronJob
	_ = cl.Get(context.Background(), types.NamespacedName{Namespace: "bench", Name: "hist-cj"}, &fetched)
	if fetched.Status.LastSuccessfulTime == nil || !fetched.Status.LastSuccessfulTime.Time.UTC().Equal(c3) {
		t.Fatalf("expected lastSuccessfulTime=%s, got %v", c3, fetched.Status.LastSuccessfulTime)
	}
}

func TestReconcile_Suspend(t *testing.T) {
	s := newTestScheme(t)
	base := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	clk := &fakeClock{now: base.Add(2 * time.Minute)}

	cj := newCronJob("bench", "susp-cj", "* * * * *", base)
	cj.Spec.Suspend = true
	cj.Finalizers = []string{FinalizerName}

	cl := fake.NewClientBuilder().
		WithIndex(&batchv1.Job{}, JobOwnerKey, JobOwner).
		WithScheme(s).
		WithStatusSubresource(&cronjobv1.CronJob{}).
		WithObjects(cj).
		Build()

	r := &CronJobReconciler{
		Client:   cl,
		Scheme:   s,
		Recorder: events.NewFakeRecorder(16),
		Clock:    clk,
	}

	reconcileOnce(t, r, "bench", "susp-cj")

	var jobs batchv1.JobList
	_ = cl.List(context.Background(), &jobs, client.InNamespace("bench"))
	if len(jobs.Items) != 0 {
		t.Fatalf("expected 0 jobs when suspended, got %d", len(jobs.Items))
	}

	var fetched cronjobv1.CronJob
	_ = cl.Get(context.Background(), types.NamespacedName{Namespace: "bench", Name: "susp-cj"}, &fetched)
	if len(fetched.Status.Conditions) != 1 || fetched.Status.Conditions[0].Status != metav1.ConditionTrue || fetched.Status.Conditions[0].Reason != "Suspended" {
		t.Fatalf("expected Ready=True Suspended condition, got %+v", fetched.Status.Conditions)
	}
}

func TestReconcile_StartingDeadlineSeconds(t *testing.T) {
	s := newTestScheme(t)
	base := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	// Due tick is 12:00:00Z, now is 12:00:45Z, deadline is 10s -> missed.
	clk := &fakeClock{now: base.Add(45 * time.Second)}

	cj := newCronJob("bench", "deadline-cj", "* * * * *", base)
	cj.Spec.StartingDeadlineSeconds = int64Ptr(10)
	cj.Finalizers = []string{FinalizerName}

	cl := fake.NewClientBuilder().
		WithIndex(&batchv1.Job{}, JobOwnerKey, JobOwner).
		WithScheme(s).
		WithStatusSubresource(&cronjobv1.CronJob{}).
		WithObjects(cj).
		Build()

	r := &CronJobReconciler{
		Client:   cl,
		Scheme:   s,
		Recorder: events.NewFakeRecorder(16),
		Clock:    clk,
	}

	reconcileOnce(t, r, "bench", "deadline-cj")

	var jobs batchv1.JobList
	_ = cl.List(context.Background(), &jobs, client.InNamespace("bench"))
	if len(jobs.Items) != 0 {
		t.Fatalf("expected 0 jobs when startingDeadlineSeconds missed, got %d", len(jobs.Items))
	}

	var fetched cronjobv1.CronJob
	_ = cl.Get(context.Background(), types.NamespacedName{Namespace: "bench", Name: "deadline-cj"}, &fetched)
	if fetched.Status.LastScheduleTime == nil || !fetched.Status.LastScheduleTime.Time.UTC().Equal(base) {
		t.Fatalf("expected lastScheduleTime advanced to %s, got %v", base, fetched.Status.LastScheduleTime)
	}
}

func TestReconcile_InvalidSchedule(t *testing.T) {
	s := newTestScheme(t)
	base := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	clk := &fakeClock{now: base}

	cj := newCronJob("bench", "bad-sched", "not a cron", base)
	cj.Finalizers = []string{FinalizerName}

	cl := fake.NewClientBuilder().
		WithIndex(&batchv1.Job{}, JobOwnerKey, JobOwner).
		WithScheme(s).
		WithStatusSubresource(&cronjobv1.CronJob{}).
		WithObjects(cj).
		Build()

	r := &CronJobReconciler{
		Client:   cl,
		Scheme:   s,
		Recorder: events.NewFakeRecorder(16),
		Clock:    clk,
	}

	reconcileOnce(t, r, "bench", "bad-sched")

	var fetched cronjobv1.CronJob
	_ = cl.Get(context.Background(), types.NamespacedName{Namespace: "bench", Name: "bad-sched"}, &fetched)
	if len(fetched.Status.Conditions) != 1 || fetched.Status.Conditions[0].Status != metav1.ConditionFalse || fetched.Status.Conditions[0].Reason != "InvalidSchedule" {
		t.Fatalf("expected Ready=False InvalidSchedule condition, got %+v", fetched.Status.Conditions)
	}
}

func TestReconcile_FinalizerCleanup(t *testing.T) {
	s := newTestScheme(t)
	base := time.Date(2026, 6, 1, 12, 0, 0, 0, time.UTC)
	clk := &fakeClock{now: base.Add(5 * time.Minute)}

	cj := newCronJob("bench", "cleanup-cj", "* * * * *", base)
	cj.Finalizers = []string{FinalizerName}
	delTime := metav1.NewTime(base.Add(4 * time.Minute))
	cj.DeletionTimestamp = &delTime

	owned1 := newOwnedJob(cj, base, jobStateActive, nil)
	owned2 := newOwnedJob(cj, base.Add(time.Minute), jobStateSucceeded, nil)
	unrelated := &batchv1.Job{
		ObjectMeta: metav1.ObjectMeta{
			Name:      "unrelated-job",
			Namespace: "bench",
		},
	}

	cl := fake.NewClientBuilder().
		WithIndex(&batchv1.Job{}, JobOwnerKey, JobOwner).
		WithScheme(s).
		WithStatusSubresource(&cronjobv1.CronJob{}).
		WithObjects(cj, owned1, owned2, unrelated).
		Build()

	r := &CronJobReconciler{
		Client:   cl,
		Scheme:   s,
		Recorder: events.NewFakeRecorder(16),
		Clock:    clk,
	}

	reconcileOnce(t, r, "bench", "cleanup-cj")

	var jobs batchv1.JobList
	_ = cl.List(context.Background(), &jobs, client.InNamespace("bench"))
	if len(jobs.Items) != 1 || jobs.Items[0].Name != "unrelated-job" {
		t.Fatalf("expected only unrelated-job to remain after cleanup, got %+v", jobs.Items)
	}

	var fetched cronjobv1.CronJob
	err := cl.Get(context.Background(), types.NamespacedName{Namespace: "bench", Name: "cleanup-cj"}, &fetched)
	// Fake client deletes objects with DeletionTimestamp once finalizers reach 0.
	if err == nil && controllerutil.ContainsFinalizer(&fetched, FinalizerName) {
		t.Fatalf("expected finalizer %q to be removed", FinalizerName)
	}
}
