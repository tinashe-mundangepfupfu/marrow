package main

import (
	"flag"
	"os"
	"time"

	batchv1 "k8s.io/api/batch/v1"
	corev1 "k8s.io/api/core/v1"
	"k8s.io/apimachinery/pkg/runtime"
	utilruntime "k8s.io/apimachinery/pkg/util/runtime"
	"k8s.io/client-go/rest"
	ctrl "sigs.k8s.io/controller-runtime"
	"sigs.k8s.io/controller-runtime/pkg/cache"
	clientconfig "sigs.k8s.io/controller-runtime/pkg/client/config"
	"sigs.k8s.io/controller-runtime/pkg/healthz"
	"sigs.k8s.io/controller-runtime/pkg/log/zap"
	metricsserver "sigs.k8s.io/controller-runtime/pkg/metrics/server"

	cronjobv1 "example.io/cronjob-operator/api/v1"
	"example.io/cronjob-operator/internal/controller"
)

var (
	scheme   = runtime.NewScheme()
	setupLog = ctrl.Log.WithName("setup")
)

func init() {
	utilruntime.Must(corev1.AddToScheme(scheme))
	utilruntime.Must(batchv1.AddToScheme(scheme))
	utilruntime.Must(cronjobv1.AddToScheme(scheme))
}

func main() {
	var (
		metricsAddr string
		probeAddr   string
		serverURL   string
		namespace   string
		resyncSecs  int
		concurrency int
		leaderElect bool
	)

	flag.StringVar(&metricsAddr, "metrics-bind-address", "127.0.0.1:8083", "The address the Prometheus metrics endpoint binds to.")
	flag.StringVar(&probeAddr, "health-probe-bind-address", "127.0.0.1:8082", "The address the health probe endpoint binds to.")
	flag.StringVar(&serverURL, "server", "", "Optional Kubernetes API server URL (e.g. http://127.0.0.1:8001 for kubectl proxy); overrides kubeconfig when set.")
	flag.StringVar(&namespace, "namespace", "", "Optional namespace to scope controller watch cache.")
	flag.IntVar(&resyncSecs, "resync-secs", 0, "Reconcile every object again after this many seconds (0 disables).")
	flag.IntVar(&concurrency, "concurrency", 2, "Number of objects reconciled at the same time.")
	flag.BoolVar(&leaderElect, "leader-elect", false, "Run only while holding the lease.")

	// Register standard --kubeconfig flag from controller-runtime.
	clientconfig.RegisterFlags(flag.CommandLine)

	zapOpts := zap.Options{Development: false}
	zapOpts.BindFlags(flag.CommandLine)
	flag.Parse()

	ctrl.SetLogger(zap.New(zap.UseFlagOptions(&zapOpts)))

	var (
		restCfg *rest.Config
		err     error
	)
	if serverURL != "" {
		restCfg = &rest.Config{Host: serverURL}
	} else {
		restCfg, err = ctrl.GetConfig()
		if err != nil {
			setupLog.Error(err, "unable to load kubeconfig")
			os.Exit(1)
		}
	}

	mgrOpts := ctrl.Options{
		Scheme: scheme,
		Metrics: metricsserver.Options{
			BindAddress: metricsAddr,
		},
		HealthProbeBindAddress: probeAddr,
		LeaderElection:         leaderElect,
		LeaderElectionID:       "cronjob-go.batch.example.io",
	}
	// Marrow's cache drops managedFields too. Without this, they take about a quarter of the memory.
	mgrOpts.Cache.DefaultTransform = cache.TransformStripManagedFields()
	if namespace != "" {
		mgrOpts.Cache.DefaultNamespaces = map[string]cache.Config{namespace: {}}
	}

	mgr, err := ctrl.NewManager(restCfg, mgrOpts)
	if err != nil {
		setupLog.Error(err, "unable to create manager")
		os.Exit(1)
	}

	reconciler := &controller.CronJobReconciler{
		Client:         mgr.GetClient(),
		Scheme:         mgr.GetScheme(),
		Recorder:       mgr.GetEventRecorder("cronjob-controller"),
		Clock:          controller.RealClock{},
		ResyncInterval: time.Duration(resyncSecs) * time.Second,
		Concurrency:    concurrency,
	}
	if err := reconciler.SetupWithManager(mgr); err != nil {
		setupLog.Error(err, "unable to create controller", "controller", "CronJob")
		os.Exit(1)
	}

	if err := mgr.AddHealthzCheck("healthz", healthz.Ping); err != nil {
		setupLog.Error(err, "unable to set up healthz check")
		os.Exit(1)
	}
	if err := mgr.AddReadyzCheck("readyz", healthz.Ping); err != nil {
		setupLog.Error(err, "unable to set up readyz check")
		os.Exit(1)
	}

	setupLog.Info("starting CronJob manager",
		"metricsAddr", metricsAddr,
		"probeAddr", probeAddr,
		"namespace", namespace,
		"server", serverURL,
		"resyncSecs", resyncSecs,
	)
	if err := mgr.Start(ctrl.SetupSignalHandler()); err != nil {
		setupLog.Error(err, "problem running manager")
		os.Exit(1)
	}
}
