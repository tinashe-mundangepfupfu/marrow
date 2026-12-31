# Marrow and Kubebuilder, 2026-12-31

The same CronJob operator, 3 runs each, with 500m CPU, 512Mi memory and 2 reconciles at a time. 1000 CronJobs with 2 Jobs each. Every number is the median, with the smallest and largest in brackets.

Marrow `v0.5.0-12-gf0f6399`, Blood 0.0.28, controller-runtime v0.25.3, go1.27.5, Kubernetes v1.37.0 on kind, arm64, 15 CPUs for Docker.

Rounds 2 and 3 ran after a pause of 5 minutes, with a script that calls the same functions. A check of the benchmark itself had stopped the run, because it looked for CPU throttling in too short a time.

## Start

| | Marrow | Kubebuilder |
|---|--:|--:|
| From start until all objects are Ready | 2.0 s (1.9 to 2.0) | 2.3 s |
| CPU time for that | 0.56 s (0.56 to 0.58) | 0.77 s (0.76 to 0.77) |
| Peak memory | 30 MiB (30 to 31) | 55 MiB (54 to 60) |

## Idle

| | Marrow | Kubebuilder |
|---|--:|--:|
| CPU, in thousandths of one | 15.7 (13.3 to 16.0) | 2.7 (2.3 to 2.7) |
| Memory | 30 MiB | 59 MiB (58 to 59) |
| API requests per minute | 60 | 30 |

## 50 changes per second

| | Marrow | Kubebuilder |
|---|--:|--:|
| Change is live, p50 | 4 ms | 4 ms |
| Change is live, p99 | 7 ms (6 to 7) | 7 ms (6 to 7) |
| Changes left behind | 0 | 0 |
| API requests per change | 1.0 | 1.0 |
| CPU time per 1,000 changes | 0.83 s (0.81 to 0.84) | 0.85 s (0.82 to 0.85) |
| Peak memory | 30 MiB | 62 MiB (62 to 63) |
| Peak memory of the container | 30 MiB (22 to 38) | 42 MiB (42 to 43) |
| CPU throttled | 0.0 s | 0.0 s |

## 100 changes per second

| | Marrow | Kubebuilder |
|---|--:|--:|
| Change is live, p50 | 4 ms (3 to 4) | 4 ms (3 to 4) |
| Change is live, p99 | 9 ms | 11 ms (8 to 12) |
| Changes left behind | 0 | 0 |
| API requests per change | 1.0 | 1.0 |
| CPU time per 1,000 changes | 0.66 s (0.65 to 0.68) | 0.70 s (0.68 to 0.71) |
| Peak memory | 30 MiB | 61 MiB (61 to 62) |
| Peak memory of the container | 32 MiB (23 to 39) | 42 MiB (41 to 42) |
| CPU throttled | 0.0 s | 0.0 s |

## 200 changes per second

| | Marrow | Kubebuilder |
|---|--:|--:|
| Change is live, p50 | 3 ms | 3 ms |
| Change is live, p99 | 16 ms (14 to 16) | 15 ms (15 to 16) |
| Changes left behind | 0 | 0 |
| API requests per change | 1.0 | 1.0 |
| CPU time per 1,000 changes | 0.59 s (0.56 to 0.59) | 0.61 s (0.61 to 0.63) |
| Peak memory | 30 MiB | 59 MiB (59 to 60) |
| Peak memory of the container | 31 MiB (22 to 39) | 40 MiB |
| CPU throttled | 0.0 s | 0.0 s |

## 400 changes per second

| | Marrow | Kubebuilder |
|---|--:|--:|
| Change is live, p50 | 3 ms | 3 ms |
| Change is live, p99 | 28 ms (28 to 30) | 29 ms (28 to 30) |
| Changes left behind | 0 | 0 |
| API requests per change | 1.0 | 1.0 |
| CPU time per 1,000 changes | 0.54 s (0.53 to 0.54) | 0.63 s (0.62 to 0.63) |
| Peak memory | 30 MiB | 60 MiB |
| Peak memory of the container | 31 MiB (22 to 38) | 40 MiB (40 to 44) |
| CPU throttled | 0.0 s | 0.0 s |

## Objects come and go

50 per second: half replace an object and its Jobs, half change one.

| | Marrow | Kubebuilder |
|---|--:|--:|
| Change is live, p50 | 4 ms | 4 ms |
| Change is live, p99 | 13 ms (12 to 16) | 13 ms (11 to 15) |
| Changes left behind | 0 | 0 |
| API requests per change | 4.2 | 4.8 (4.7 to 4.8) |
| CPU time per 1,000 changes | 2.07 s (2.03 to 2.07) | 2.46 s (2.45 to 2.46) |
| Peak memory | 30 MiB (30 to 31) | 62 MiB (61 to 62) |
| Peak memory of the container | 23 MiB (23 to 31) | 46 MiB (45 to 47) |
| CPU throttled | 0.0 s | 0.0 s |
| Object is gone, p99 | 13 ms (12 to 16) | 12 ms (11 to 14) |
| Failed reconciles, retried | 0 | 997 (895 to 1029) |

## Outage

All writes of the operator fail for 15 seconds while 50 changes per second go on. Both retry an object after 5 ms, then after twice as long each time, so the last retry comes about 10 s after the outage, and Marrow's up to 10% later. Kubebuilder's logger drops repeated lines, Marrow's does not.

| | Marrow | Kubebuilder |
|---|--:|--:|
| Until everything is live again | 11.1 s (11.0 to 11.2) | 10.2 s |
| Failed reconciles | 8000 (7998 to 8011) | 8001 (7999 to 8001) |
| API requests | 9437 (9431 to 9448) | 9387 (9384 to 9387) |
| Log lines | 8000 (7998 to 8011) | 1564 (1561 to 1570) |
| CPU time | 3.23 s (3.17 to 3.25) | 2.97 s (2.93 to 3.00) |
| Peak memory | 31 MiB (30 to 31) | 65 MiB (64 to 65) |

Image: Marrow 9.6 MB to download, 20 MB unpacked. Kubebuilder 10.8 MB to download, 34 MB unpacked.
Restarts: Marrow 0, Kubebuilder 0.
