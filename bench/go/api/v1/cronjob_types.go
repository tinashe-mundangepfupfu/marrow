package v1

import (
	metav1 "k8s.io/apimachinery/pkg/apis/meta/v1"
)

// ConcurrencyPolicy describes how concurrent executions of a CronJob are handled.
// +kubebuilder:validation:Enum=Allow;Forbid;Replace
type ConcurrencyPolicy string

const (
	// AllowPolicy allows concurrently running Jobs.
	AllowPolicy ConcurrencyPolicy = "Allow"

	// ForbidPolicy skips the new Job run if a previous Job is still active.
	ForbidPolicy ConcurrencyPolicy = "Forbid"

	// ReplacePolicy deletes currently active Jobs and starts a replacement Job.
	ReplacePolicy ConcurrencyPolicy = "Replace"
)

const (
	// DefaultSuccessfulJobsHistoryLimit is the default number of succeeded finished Jobs retained.
	DefaultSuccessfulJobsHistoryLimit int32 = 3

	// DefaultFailedJobsHistoryLimit is the default number of failed finished Jobs retained.
	DefaultFailedJobsHistoryLimit int32 = 1

	// DefaultJobImage is the default container image used for spawned Jobs.
	DefaultJobImage = "busybox:latest"
)

// CronJobSpec defines the desired state of a CronJob resource (batch.example.io/v1).
type CronJobSpec struct {
	// Schedule is a UTC 5-field cron expression or @alias (e.g. "*/5 * * * *" or "@hourly").
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:validation:MaxLength=128
	Schedule string `json:"schedule"`

	// ConcurrencyPolicy specifies how to treat concurrent executions of a Job.
	// +kubebuilder:default=Allow
	// +optional
	ConcurrencyPolicy ConcurrencyPolicy `json:"concurrencyPolicy,omitempty"`

	// Suspend suppresses subsequent executions when true while preserving status.
	// +kubebuilder:default=false
	// +optional
	Suspend bool `json:"suspend,omitempty"`

	// SuccessfulJobsHistoryLimit is the number of successful finished Jobs to retain.
	// +kubebuilder:validation:Minimum=0
	// +kubebuilder:validation:Maximum=100
	// +kubebuilder:default=3
	// +optional
	SuccessfulJobsHistoryLimit *int32 `json:"successfulJobsHistoryLimit,omitempty"`

	// FailedJobsHistoryLimit is the number of failed finished Jobs to retain.
	// +kubebuilder:validation:Minimum=0
	// +kubebuilder:validation:Maximum=100
	// +kubebuilder:default=1
	// +optional
	FailedJobsHistoryLimit *int32 `json:"failedJobsHistoryLimit,omitempty"`

	// StartingDeadlineSeconds is an optional deadline in seconds for starting a missed Job.
	// +kubebuilder:validation:Minimum=1
	// +optional
	StartingDeadlineSeconds *int64 `json:"startingDeadlineSeconds,omitempty"`

	// JobImage is the container image used for spawned Jobs.
	// +kubebuilder:validation:MinLength=1
	// +kubebuilder:default="busybox:latest"
	// +optional
	JobImage string `json:"jobImage,omitempty"`

	// JobCommand is the list of command arguments passed to spawned Jobs.
	// +optional
	JobCommand []string `json:"jobCommand,omitempty"`
}

// EffectiveConcurrencyPolicy returns the configured concurrency policy or AllowPolicy if unset.
func (s CronJobSpec) EffectiveConcurrencyPolicy() ConcurrencyPolicy {
	if s.ConcurrencyPolicy == "" {
		return AllowPolicy
	}
	return s.ConcurrencyPolicy
}

// EffectiveSuccessfulJobsHistoryLimit returns the configured limit or DefaultSuccessfulJobsHistoryLimit.
func (s CronJobSpec) EffectiveSuccessfulJobsHistoryLimit() int32 {
	if s.SuccessfulJobsHistoryLimit == nil {
		return DefaultSuccessfulJobsHistoryLimit
	}
	if *s.SuccessfulJobsHistoryLimit < 0 {
		return 0
	}
	return *s.SuccessfulJobsHistoryLimit
}

// EffectiveFailedJobsHistoryLimit returns the configured limit or DefaultFailedJobsHistoryLimit.
func (s CronJobSpec) EffectiveFailedJobsHistoryLimit() int32 {
	if s.FailedJobsHistoryLimit == nil {
		return DefaultFailedJobsHistoryLimit
	}
	if *s.FailedJobsHistoryLimit < 0 {
		return 0
	}
	return *s.FailedJobsHistoryLimit
}

// EffectiveJobImage returns the configured container image or DefaultJobImage if unset.
func (s CronJobSpec) EffectiveJobImage() string {
	if s.JobImage == "" {
		return DefaultJobImage
	}
	return s.JobImage
}

// CronJobStatus defines the observed state of a CronJob resource.
type CronJobStatus struct {
	// ObservedGeneration is the most recent .metadata.generation processed by the controller.
	// +optional
	ObservedGeneration int64 `json:"observedGeneration,omitempty"`

	// ActiveJobs contains deterministically sorted names of currently active owned Jobs.
	// +optional
	ActiveJobs []string `json:"activeJobs,omitempty"`

	// LastScheduleTime is the UTC RFC 3339 timestamp of the most recently scheduled tick.
	// +optional
	LastScheduleTime *metav1.Time `json:"lastScheduleTime,omitempty"`

	// LastSuccessfulTime is the UTC RFC 3339 timestamp of the most recent succeeded owned Job.
	// +optional
	LastSuccessfulTime *metav1.Time `json:"lastSuccessfulTime,omitempty"`

	// Conditions represents the current status conditions of the CronJob (including "Ready").
	// +optional
	Conditions []metav1.Condition `json:"conditions,omitempty"`
}

// +kubebuilder:object:root=true
// +kubebuilder:subresource:status
// +kubebuilder:resource:shortName=cj
// +kubebuilder:printcolumn:name="Schedule",type=string,JSONPath=`.spec.schedule`
// +kubebuilder:printcolumn:name="Suspend",type=boolean,JSONPath=`.spec.suspend`
// +kubebuilder:printcolumn:name="Active",type=string,JSONPath=`.status.activeJobs`
// +kubebuilder:printcolumn:name="LastSchedule",type=date,JSONPath=`.status.lastScheduleTime`,priority=1

// CronJob schedules periodic batch/v1 Job workloads (batch.example.io/v1).
type CronJob struct {
	metav1.TypeMeta   `json:",inline"`
	metav1.ObjectMeta `json:"metadata,omitempty"`

	Spec   CronJobSpec   `json:"spec,omitempty"`
	Status CronJobStatus `json:"status,omitempty"`
}

// +kubebuilder:object:root=true

// CronJobList contains a list of CronJob resources.
type CronJobList struct {
	metav1.TypeMeta `json:",inline"`
	metav1.ListMeta `json:"metadata,omitempty"`
	Items           []CronJob `json:"items"`
}

func init() {
	SchemeBuilder.Register(&CronJob{}, &CronJobList{})
}
