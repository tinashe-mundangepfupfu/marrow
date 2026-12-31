package controller

import (
	"context"
	"fmt"
	"slices"
	"sort"
	"time"

	"github.com/robfig/cron/v3"
	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	apierrors "k8s.io/apimachinery/pkg/api/errors"
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
	"k8s.io/apimachinery/pkg/runtime"
	"k8s.io/client-go/tools/events"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/builder"
	"sigs.k8s.io/controller-runtime/pkg/client"
	"sigs.k8s.io/controller-runtime/pkg/controller"
	"sigs.k8s.io/controller-runtime/pkg/controller/controllerutil"
	"sigs.k8s.io/controller-runtime/pkg/log"
	"sigs.k8s.io/controller-runtime/pkg/predicate"

	cronjobv1 "example.io/cronjob-operator/api/v1"
)

const (
	// FinalizerName is attached to every CronJob so owned Jobs are explicitly cleaned up before deletion.
	FinalizerName = "batch.example.io/cronjob-cleanup"

	// ScheduledAtAnnotation records the RFC 3339 UTC scheduled tick timestamp on child Jobs.
	ScheduledAtAnnotation = "batch.example.io/scheduled-at"

	// CronJobLabel links child Jobs back to their owning CronJob name.
	CronJobLabel = "cronjob"

	// ConditionReady is the standard readiness condition type reported in CronJobStatus.
	ConditionReady = "Ready"
)

// Clock supplies the current wall-clock time (injectable for deterministic tests).
type Clock interface {
	Now() time.Time
}

// RealClock delegates to time.Now().UTC().
type RealClock struct{}

// Now returns the current UTC time.
func (RealClock) Now() time.Time {
	return time.Now().UTC()
}

// CronJobReconciler reconciles a batch.example.io/v1 CronJob object.
type CronJobReconciler struct {
	client.Client
	Scheme   *runtime.Scheme
	Recorder events.EventRecorder
	Clock    Clock
	// ResyncInterval reconciles every object again after this time. 0 waits for its next tick.
	ResyncInterval time.Duration
	Concurrency    int
}

// +kubebuilder:rbac:groups=batch.example.io,resources=cronjobs,verbs=get;list;watch;create;update;patch;delete
// +kubebuilder:rbac:groups=batch.example.io,resources=cronjobs/status,verbs=get;update;patch
// +kubebuilder:rbac:groups=batch.example.io,resources=cronjobs/finalizers,verbs=update
// +kubebuilder:rbac:groups=batch,resources=jobs,verbs=get;list;watch;create;update;patch;delete
// +kubebuilder:rbac:groups=events.k8s.io,resources=events,verbs=create;patch
// +kubebuilder:rbac:groups="",resources=events,verbs=create;patch

// Reconcile implements the Kubernetes reconciliation loop for batch.example.io/v1 CronJob.
func (r *CronJobReconciler) Reconcile(ctx context.Context, req ctrl.Request) (ctrl.Result, error) {
	logger := log.FromContext(ctx)

	var cj cronjobv1.CronJob
	if err := r.Get(ctx, req.NamespacedName, &cj); err != nil {
		return ctrl.Result{}, client.IgnoreNotFound(err)
	}

	now := r.now().UTC().Truncate(time.Second)

	// 1. Deletion / finalizer cleanup flow.
	if !cj.DeletionTimestamp.IsZero() {
		if controllerutil.ContainsFinalizer(&cj, FinalizerName) {
			owned, err := r.listOwnedJobs(ctx, &cj)
			if err != nil {
				return ctrl.Result{}, err
			}
			for i := range owned {
				if err := r.deleteJobIfExists(ctx, &owned[i]); err != nil {
					return ctrl.Result{}, err
				}
			}
			if len(owned) > 0 {
				r.emitEvent(&cj, corev1.EventTypeNormal, "CleanedUp", "DeleteOwnedJobs",
					"deleted %d owned Job(s) during CronJob cleanup", len(owned))
			}
			controllerutil.RemoveFinalizer(&cj, FinalizerName)
			if err := r.Update(ctx, &cj); err != nil {
				return ctrl.Result{}, err
			}
		}
		return ctrl.Result{}, nil
	}

	// 2. Attach finalizer before first reconcile.
	if !controllerutil.ContainsFinalizer(&cj, FinalizerName) {
		controllerutil.AddFinalizer(&cj, FinalizerName)
		if err := r.Update(ctx, &cj); err != nil {
			return ctrl.Result{}, err
		}
	}

	originalStatus := cj.Status.DeepCopy()

	// 3. Validate and parse cron schedule (standard 5-field + @hourly/@daily/etc.).
	sched, err := cron.ParseStandard(cj.Spec.Schedule)
	if err != nil {
		msg := fmt.Sprintf("invalid cron schedule %q: %v", cj.Spec.Schedule, err)
		r.emitEvent(&cj, corev1.EventTypeWarning, "InvalidSchedule", "ValidateSchedule", "%s", msg)
		cj.Status.ObservedGeneration = cj.Generation
		setReadyCondition(&cj.Status.Conditions, metav1.ConditionFalse, "InvalidSchedule", msg, cj.Generation, now)
		if err := r.updateStatusIfChanged(ctx, &cj, originalStatus); err != nil {
			return ctrl.Result{}, err
		}
		return ctrl.Result{}, nil
	}

	// 4. List owned batch/v1 Jobs and partition into active / succeeded / failed.
	owned, err := r.listOwnedJobs(ctx, &cj)
	if err != nil {
		return ctrl.Result{}, err
	}

	var active, succeeded, failed []batchv1.Job
	for i := range owned {
		switch classifyJob(&owned[i]) {
		case jobStateSucceeded:
			succeeded = append(succeeded, owned[i])
		case jobStateFailed:
			failed = append(failed, owned[i])
		default:
			active = append(active, owned[i])
		}
	}

	// 5. Enforce history limits by pruning oldest excess finished Jobs.
	if err := r.pruneHistory(ctx, succeeded, cj.Spec.EffectiveSuccessfulJobsHistoryLimit()); err != nil {
		return ctrl.Result{}, err
	}
	if err := r.pruneHistory(ctx, failed, cj.Spec.EffectiveFailedJobsHistoryLimit()); err != nil {
		return ctrl.Result{}, err
	}

	activeNames := make([]string, 0, len(active))
	for i := range active {
		activeNames = append(activeNames, active[i].Name)
	}
	lastSched := cj.Status.LastScheduleTime.DeepCopy()
	lastSucc := computeLatestSuccessfulTime(cj.Status.LastSuccessfulTime, succeeded)

	// 6. Suspended CronJobs update status cleanly without spawning any new Jobs.
	if cj.Spec.Suspend {
		applyStatusFields(&cj, activeNames, lastSched, lastSucc)
		setReadyCondition(&cj.Status.Conditions, metav1.ConditionTrue, "Suspended", "CronJob scheduling is suspended", cj.Generation, now)
		if err := r.updateStatusIfChanged(ctx, &cj, originalStatus); err != nil {
			return ctrl.Result{}, err
		}
		return ctrl.Result{}, nil
	}

	// 7. Evaluate whether a scheduled tick is due at now.
	if dueTick, ok := computeDueTick(sched, &cj, now); ok {
		tickTime := dueTick.UTC().Truncate(time.Second)
		tickRFC3339 := tickTime.Format(time.RFC3339)
		targetName := JobNameForTick(cj.Name, tickTime)

		missedDeadline := cj.Spec.StartingDeadlineSeconds != nil &&
			now.Unix() > tickTime.Unix() &&
			(now.Unix()-tickTime.Unix()) > *cj.Spec.StartingDeadlineSeconds

		if missedDeadline {
			r.emitEvent(&cj, corev1.EventTypeWarning, "MissDeadline", "ScheduleJob",
				"missed starting deadline for scheduled tick %s", tickRFC3339)
			t := metav1.NewTime(tickTime)
			lastSched = &t
		} else if hasJobNamed(owned, targetName) {
			// Crash/409 recovery: Job already exists from an earlier attempt whose status write failed.
			t := metav1.NewTime(tickTime)
			lastSched = &t
		} else {
			switch cj.Spec.EffectiveConcurrencyPolicy() {
			case cronjobv1.AllowPolicy:
				created, err := r.createChildJob(ctx, &cj, tickTime)
				if err != nil {
					return ctrl.Result{}, err
				}
				if !slices.Contains(activeNames, targetName) {
					activeNames = append(activeNames, targetName)
				}
				if created {
					r.emitEvent(&cj, corev1.EventTypeNormal, "Scheduled", "CreateJob",
						"created Job %s for tick %s", targetName, tickRFC3339)
				}
				t := metav1.NewTime(tickTime)
				lastSched = &t

			case cronjobv1.ForbidPolicy:
				if len(active) > 0 {
					r.emitEvent(&cj, corev1.EventTypeNormal, "ForbidConcurrent", "SkipJob",
						"skipped tick %s because %d active Job(s) remain", tickRFC3339, len(active))
					t := metav1.NewTime(tickTime)
					lastSched = &t
				} else {
					created, err := r.createChildJob(ctx, &cj, tickTime)
					if err != nil {
						return ctrl.Result{}, err
					}
					if !slices.Contains(activeNames, targetName) {
						activeNames = append(activeNames, targetName)
					}
					if created {
						r.emitEvent(&cj, corev1.EventTypeNormal, "Scheduled", "CreateJob",
							"created Job %s for tick %s", targetName, tickRFC3339)
					}
					t := metav1.NewTime(tickTime)
					lastSched = &t
				}

			case cronjobv1.ReplacePolicy:
				for i := range active {
					if err := r.deleteJobIfExists(ctx, &active[i]); err != nil {
						return ctrl.Result{}, err
					}
				}
				activeNames = activeNames[:0]
				created, err := r.createChildJob(ctx, &cj, tickTime)
				if err != nil {
					return ctrl.Result{}, err
				}
				activeNames = append(activeNames, targetName)
				if created {
					r.emitEvent(&cj, corev1.EventTypeNormal, "Scheduled", "ReplaceJob",
						"replaced active Job(s) with %s for tick %s", targetName, tickRFC3339)
				}
				t := metav1.NewTime(tickTime)
				lastSched = &t
			}
		}
	}

	// 8. Stamp deterministic status (zero-write idempotent when unchanged).
	applyStatusFields(&cj, activeNames, lastSched, lastSucc)
	setReadyCondition(&cj.Status.Conditions, metav1.ConditionTrue, "Synced", "CronJob schedule reconciled", cj.Generation, now)
	if err := r.updateStatusIfChanged(ctx, &cj, originalStatus); err != nil {
		return ctrl.Result{}, err
	}

	delay := r.computeRequeueAfter(sched, now)
	logger.V(1).Info("reconciled CronJob", "name", cj.Name, "activeJobs", len(cj.Status.ActiveJobs), "requeueAfter", delay)
	return ctrl.Result{RequeueAfter: delay}, nil
}

// SetupWithManager sets up the controller with the Manager, watching CronJobs and owned batch/v1 Jobs.
func (r *CronJobReconciler) SetupWithManager(mgr ctrl.Manager) error {
	if err := mgr.GetFieldIndexer().IndexField(context.Background(), &batchv1.Job{}, JobOwnerKey, JobOwner); err != nil {
		return err
	}
	return ctrl.NewControllerManagedBy(mgr).
		// As in Marrow, a status update of its own does not reconcile the object again.
		For(&cronjobv1.CronJob{}, builder.WithPredicates(predicate.GenerationChangedPredicate{})).
		Owns(&batchv1.Job{}).
		WithOptions(controller.Options{MaxConcurrentReconciles: r.Concurrency}).
		Complete(r)
}

// JobNameForTick returns the deterministic child Job name for cronJobName at tick.
func JobNameForTick(cronJobName string, tick time.Time) string {
	return fmt.Sprintf("%s-%d", cronJobName, tick.UTC().Unix())
}

func (r *CronJobReconciler) now() time.Time {
	if r.Clock != nil {
		return r.Clock.Now()
	}
	return RealClock{}.Now()
}

func (r *CronJobReconciler) computeRequeueAfter(sched cron.Schedule, now time.Time) time.Duration {
	nextTick := sched.Next(now)
	var untilNext time.Duration
	if !nextTick.IsZero() && nextTick.After(now) {
		untilNext = nextTick.Sub(now)
	}
	if r.ResyncInterval > 0 {
		if untilNext > 0 && untilNext < r.ResyncInterval {
			return untilNext
		}
		return r.ResyncInterval
	}
	if untilNext > 0 {
		return untilNext
	}
	return 2 * time.Second
}

func (r *CronJobReconciler) emitEvent(obj runtime.Object, eventType, reason, action, noteFmt string, args ...any) {
	if r.Recorder == nil {
		return
	}
	r.Recorder.Eventf(obj, nil, eventType, reason, action, noteFmt, args...)
}

func (r *CronJobReconciler) listOwnedJobs(ctx context.Context, owner *cronjobv1.CronJob) ([]batchv1.Job, error) {
	var owned batchv1.JobList
	err := r.List(ctx, &owned, client.InNamespace(owner.Namespace), client.MatchingFields{JobOwnerKey: string(owner.UID)})
	return owned.Items, err
}

// JobOwnerKey indexes the cached Jobs by the UID of the CronJob that controls them, as in the CronJob
// tutorial of Kubebuilder. Marrow's cache has such an index built in.
const JobOwnerKey = ".metadata.controller"

// JobOwner returns the key of a Job for JobOwnerKey.
func JobOwner(obj client.Object) []string {
	owner := metav1.GetControllerOf(obj)
	if owner == nil || owner.APIVersion != cronjobv1.GroupVersion.String() || owner.Kind != "CronJob" {
		return nil
	}
	return []string{string(owner.UID)}
}

type jobState int

const (
	jobStateActive jobState = iota
	jobStateSucceeded
	jobStateFailed
)

func classifyJob(job *batchv1.Job) jobState {
	for i := range job.Status.Conditions {
		c := job.Status.Conditions[i]
		if c.Type == batchv1.JobComplete && c.Status == corev1.ConditionTrue {
			return jobStateSucceeded
		}
		if c.Type == batchv1.JobFailed && c.Status == corev1.ConditionTrue {
			return jobStateFailed
		}
	}
	if job.Status.Active == 0 {
		if job.Status.Succeeded > 0 {
			return jobStateSucceeded
		}
		if job.Status.Failed > 0 {
			return jobStateFailed
		}
	}
	return jobStateActive
}

func jobScheduledTime(job *batchv1.Job) time.Time {
	if job.Annotations != nil {
		if raw, ok := job.Annotations[ScheduledAtAnnotation]; ok && raw != "" {
			if parsed, err := time.Parse(time.RFC3339, raw); err == nil {
				return parsed.UTC()
			}
		}
	}
	return job.CreationTimestamp.Time.UTC()
}

func (r *CronJobReconciler) deleteJobIfExists(ctx context.Context, job *batchv1.Job) error {
	propagation := metav1.DeletePropagationBackground
	err := r.Delete(ctx, job, &client.DeleteOptions{PropagationPolicy: &propagation})
	if apierrors.IsNotFound(err) {
		return nil
	}
	return err
}

func (r *CronJobReconciler) pruneHistory(ctx context.Context, jobs []batchv1.Job, limit int32) error {
	lim := int(limit)
	if len(jobs) <= lim {
		return nil
	}
	sorted := make([]batchv1.Job, len(jobs))
	copy(sorted, jobs)
	sort.Slice(sorted, func(i, j int) bool {
		ti := jobScheduledTime(&sorted[i])
		tj := jobScheduledTime(&sorted[j])
		if !ti.Equal(tj) {
			return ti.Before(tj)
		}
		return sorted[i].Name < sorted[j].Name
	})
	excess := len(sorted) - lim
	for i := 0; i < excess; i++ {
		if err := r.deleteJobIfExists(ctx, &sorted[i]); err != nil {
			return err
		}
	}
	return nil
}

func (r *CronJobReconciler) createChildJob(ctx context.Context, owner *cronjobv1.CronJob, tickTime time.Time) (bool, error) {
	job, err := r.buildChildJob(owner, tickTime)
	if err != nil {
		return false, err
	}
	if err := r.Create(ctx, job); err != nil {
		if apierrors.IsAlreadyExists(err) {
			return false, nil
		}
		return false, err
	}
	return true, nil
}

func (r *CronJobReconciler) buildChildJob(owner *cronjobv1.CronJob, tickTime time.Time) (*batchv1.Job, error) {
	name := JobNameForTick(owner.Name, tickTime)
	tickRFC3339 := tickTime.UTC().Format(time.RFC3339)

	cmd := make([]string, len(owner.Spec.JobCommand))
	copy(cmd, owner.Spec.JobCommand)

	job := &batchv1.Job{
		ObjectMeta: metav1.ObjectMeta{
			Name:      name,
			Namespace: owner.Namespace,
			Labels: map[string]string{
				CronJobLabel: owner.Name,
			},
			Annotations: map[string]string{
				ScheduledAtAnnotation: tickRFC3339,
			},
		},
		Spec: batchv1.JobSpec{
			Template: corev1.PodTemplateSpec{
				ObjectMeta: metav1.ObjectMeta{
					Labels: map[string]string{
						CronJobLabel: owner.Name,
					},
				},
				Spec: corev1.PodSpec{
					RestartPolicy: corev1.RestartPolicyOnFailure,
					Containers: []corev1.Container{
						{
							Name:    "job",
							Image:   owner.Spec.EffectiveJobImage(),
							Command: cmd,
						},
					},
				},
			},
		},
	}

	if r.Scheme != nil {
		if err := ctrl.SetControllerReference(owner, job, r.Scheme); err != nil {
			return nil, err
		}
	}
	return job, nil
}

func hasJobNamed(jobs []batchv1.Job, name string) bool {
	for i := range jobs {
		if jobs[i].Name == name {
			return true
		}
	}
	return false
}

// computeDueTick returns the most recent scheduled tick <= now that has not yet been scheduled,
// matching the exact semantics of Marrow's compute_due_tick.
func computeDueTick(sched cron.Schedule, obj *cronjobv1.CronJob, now time.Time) (time.Time, bool) {
	nowUTC := now.UTC().Truncate(time.Second)

	if obj.Status.LastScheduleTime != nil && !obj.Status.LastScheduleTime.IsZero() {
		last := obj.Status.LastScheduleTime.Time.UTC().Truncate(time.Second)
		if !nowUTC.After(last) {
			return time.Time{}, false
		}
		return latestTickInRange(sched, last, nowUTC, false)
	}

	if !obj.CreationTimestamp.IsZero() {
		created := obj.CreationTimestamp.Time.UTC().Truncate(time.Second)
		if nowUTC.Before(created) {
			return time.Time{}, false
		}
		return latestTickInRange(sched, created, nowUTC, true)
	}

	// Fallback when neither LastScheduleTime nor CreationTimestamp is populated:
	// check whether the current minute matches the schedule.
	minuteStart := nowUTC.Truncate(time.Minute)
	if sched.Next(minuteStart.Add(-time.Second)).Equal(minuteStart) {
		return minuteStart, true
	}
	return time.Time{}, false
}

func latestTickInRange(sched cron.Schedule, start, end time.Time, inclusiveStart bool) (time.Time, bool) {
	cursor := start
	if inclusiveStart {
		cursor = start.Add(-time.Second)
	}
	// Guard against extreme multi-year gaps on per-minute schedules.
	const maxSteps = 100000
	var latest time.Time
	found := false
	for steps := 0; steps < maxSteps; steps++ {
		next := sched.Next(cursor).UTC()
		if next.IsZero() || next.After(end) {
			break
		}
		latest = next
		found = true
		cursor = next
	}
	return latest, found
}

func computeLatestSuccessfulTime(prev *metav1.Time, succeeded []batchv1.Job) *metav1.Time {
	best := prev.DeepCopy()
	for i := range succeeded {
		var candidate time.Time
		if succeeded[i].Status.CompletionTime != nil && !succeeded[i].Status.CompletionTime.IsZero() {
			candidate = succeeded[i].Status.CompletionTime.Time.UTC().Truncate(time.Second)
		} else {
			candidate = jobScheduledTime(&succeeded[i]).UTC().Truncate(time.Second)
		}
		if candidate.IsZero() {
			continue
		}
		if best == nil || candidate.After(best.Time.UTC().Truncate(time.Second)) {
			t := metav1.NewTime(candidate)
			best = &t
		}
	}
	return best
}

func applyStatusFields(
	cj *cronjobv1.CronJob,
	activeNames []string,
	lastSched *metav1.Time,
	lastSucc *metav1.Time,
) {
	sortedActive := make([]string, len(activeNames))
	copy(sortedActive, activeNames)
	sort.Strings(sortedActive)
	if len(sortedActive) == 0 {
		sortedActive = nil
	}

	cj.Status.ObservedGeneration = cj.Generation
	cj.Status.ActiveJobs = sortedActive
	cj.Status.LastScheduleTime = lastSched
	cj.Status.LastSuccessfulTime = lastSucc
}

func setReadyCondition(
	conditions *[]metav1.Condition,
	status metav1.ConditionStatus,
	reason, message string,
	observedGen int64,
	now time.Time,
) {
	nowTime := metav1.NewTime(now.UTC().Truncate(time.Second))
	for i := range *conditions {
		if (*conditions)[i].Type == ConditionReady {
			existing := &(*conditions)[i]
			if existing.Status != status {
				existing.LastTransitionTime = nowTime
			}
			existing.Status = status
			existing.Reason = reason
			existing.Message = message
			existing.ObservedGeneration = observedGen
			return
		}
	}
	*conditions = append(*conditions, metav1.Condition{
		Type:               ConditionReady,
		Status:             status,
		Reason:             reason,
		Message:            message,
		ObservedGeneration: observedGen,
		LastTransitionTime: nowTime,
	})
}

func (r *CronJobReconciler) updateStatusIfChanged(
	ctx context.Context,
	cj *cronjobv1.CronJob,
	original *cronjobv1.CronJobStatus,
) error {
	if statusEqual(original, &cj.Status) {
		return nil
	}
	return r.Status().Update(ctx, cj)
}

func statusEqual(a, b *cronjobv1.CronJobStatus) bool {
	if a.ObservedGeneration != b.ObservedGeneration {
		return false
	}
	if !slices.Equal(a.ActiveJobs, b.ActiveJobs) {
		return false
	}
	if !metaTimeEqual(a.LastScheduleTime, b.LastScheduleTime) {
		return false
	}
	if !metaTimeEqual(a.LastSuccessfulTime, b.LastSuccessfulTime) {
		return false
	}
	if len(a.Conditions) != len(b.Conditions) {
		return false
	}
	for i := range a.Conditions {
		ca, cb := a.Conditions[i], b.Conditions[i]
		if ca.Type != cb.Type ||
			ca.Status != cb.Status ||
			ca.Reason != cb.Reason ||
			ca.Message != cb.Message ||
			ca.ObservedGeneration != cb.ObservedGeneration ||
			!ca.LastTransitionTime.Time.UTC().Truncate(time.Second).Equal(cb.LastTransitionTime.Time.UTC().Truncate(time.Second)) {
			return false
		}
	}
	return true
}

func metaTimeEqual(a, b *metav1.Time) bool {
	if a == nil && b == nil {
		return true
	}
	if a == nil || b == nil {
		return false
	}
	return a.Time.UTC().Truncate(time.Second).Equal(b.Time.UTC().Truncate(time.Second))
}
