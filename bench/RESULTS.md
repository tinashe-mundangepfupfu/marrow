# Marrow and Kubebuilder, 2026-12-31

The same CronJob operator, 3 runs each, with 500m CPU, 512Mi memory and 2 reconciles at a time. 1000 CronJobs with 2 Jobs each. Every number is the median, with the smallest and largest in brackets.

Marrow `v0.5.0-8-g70df651`, Blood 0.0.28, controller-runtime v0.25.3, go1.27.5, Kubernetes v1.37.0 on kind, arm64, 15 CPUs for Docker.

## Start

| | Marrow | Kubebuilder |
|---|--:|--:|
| From start until all objects are Ready | 1.9 s (1.9 to 2.0) | 2.3 s |
| CPU time for that | 0.51 s (0.51 to 0.52) | 0.79 s (0.79 to 0.80) |
| Peak memory | 34 MB (33 to 34) | 60 MB (60 to 61) |

## Idle

| | Marrow | Kubebuilder |
|---|--:|--:|
| CPU, in thousandths of one | 11.0 (11.0 to 11.7) | 3.0 (2.7 to 3.0) |
| Memory | 34 MB | 66 MB (65 to 69) |
| API requests per minute | 60 | 30 |

## 50 changes per second

| | Marrow | Kubebuilder |
|---|--:|--:|
| Change is live, p50 | 4 ms | 4 ms |
| Change is live, p99 | 6 ms | 6 ms |
| Changes left behind | 0 | 0 |
| Wait in the queue, p99 | 1 ms | 1 ms |
| API requests per change | 1.0 | 1.0 |
| CPU time per 1,000 changes | 0.77 s (0.76 to 0.77) | 0.87 s (0.86 to 0.87) |
| Peak memory | 34 MB | 71 MB (69 to 72) |
| Peak memory of the container | 39 MB (23 to 54) | 52 MB (50 to 53) |
| CPU throttled | 0.0 s | 0.0 s |

## 100 changes per second

| | Marrow | Kubebuilder |
|---|--:|--:|
| Change is live, p50 | 3 ms | 3 ms |
| Change is live, p99 | 8 ms (7 to 8) | 8 ms (8 to 9) |
| Changes left behind | 0 | 0 |
| Wait in the queue, p99 | 1 ms | 1 ms |
| API requests per change | 1.0 | 1.0 |
| CPU time per 1,000 changes | 0.63 s (0.62 to 0.63) | 0.73 s (0.73 to 0.74) |
| Peak memory | 34 MB (34 to 35) | 70 MB (66 to 70) |
| Peak memory of the container | 40 MB (23 to 54) | 54 MB (48 to 56) |
| CPU throttled | 0.0 s | 0.0 s |

## 200 changes per second

| | Marrow | Kubebuilder |
|---|--:|--:|
| Change is live, p50 | 3 ms | 3 ms |
| Change is live, p99 | 11 ms (10 to 13) | 12 ms (11 to 13) |
| Changes left behind | 0 | 0 |
| Wait in the queue, p99 | 1 ms | 1 ms |
| API requests per change | 1.0 | 1.0 |
| CPU time per 1,000 changes | 0.53 s (0.51 to 0.54) | 0.65 s (0.64 to 0.65) |
| Peak memory | 34 MB (34 to 35) | 68 MB (65 to 70) |
| Peak memory of the container | 40 MB (23 to 54) | 55 MB (48 to 56) |
| CPU throttled | 0.0 s | 0.0 s |

## 400 changes per second

| | Marrow | Kubebuilder |
|---|--:|--:|
| Change is live, p50 | 3 ms | 3 ms |
| Change is live, p99 | 26 ms (24 to 28) | 24 ms (24 to 27) |
| Changes left behind | 0 | 0 |
| Wait in the queue, p99 | 9 ms (8 to 9) | 10 ms (10 to 32) |
| API requests per change | 1.0 | 1.0 |
| CPU time per 1,000 changes | 0.47 s (0.47 to 0.48) | 0.65 s |
| Peak memory | 34 MB (34 to 35) | 68 MB (66 to 70) |
| Peak memory of the container | 23 MB (23 to 40) | 54 MB (49 to 56) |
| CPU throttled | 0.0 s | 0.0 s |

## Objects come and go

50 per second: half replace an object and its Jobs, half change one.

| | Marrow | Kubebuilder |
|---|--:|--:|
| Change is live, p50 | 4 ms | 4 ms |
| Change is live, p99 | 8 ms (8 to 12) | 10 ms (9 to 11) |
| Changes left behind | 0 | 0 |
| Wait in the queue, p99 | 10 ms | 10 ms |
| API requests per change | 4.2 | 4.9 |
| CPU time per 1,000 changes | 1.88 s (1.87 to 1.88) | 2.35 s (2.35 to 2.40) |
| Peak memory | 34 MB (34 to 35) | 70 MB (69 to 71) |
| Peak memory of the container | 24 MB (23 to 25) | 55 MB (50 to 57) |
| CPU throttled | 0.0 s | 0.0 s |
| Object is gone, p99 | 11 ms (10 to 14) | 12 ms (11 to 15) |
| Failed reconciles, retried | 0 | 1177 (1160 to 1184) |

## Outage

All writes of the operator fail for 15 seconds while 50 changes per second go on.

| | Marrow | Kubebuilder |
|---|--:|--:|
| Until everything is live again | 11.0 s (10.9 to 11.0) | 10.2 s |
| Failed reconciles | 7999 (7994 to 8000) | 7998 (7998 to 8001) |
| API requests | 9433 (9430 to 9437) | 9385 (9384 to 9387) |
| Log lines | 7999 (7994 to 8000) | 1564 (1559 to 1569) |
| CPU time | 3.12 s (3.10 to 3.16) | 3.09 s (3.07 to 3.09) |
| Peak memory | 35 MB | 73 MB (72 to 73) |

Image size: Marrow 177 MB, Kubebuilder 47 MB.
Restarts: Marrow 0, Kubebuilder 0.
