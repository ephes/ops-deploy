# mediahelm_worker

A Mac that converts images and videos for the [intake of Mediahelm](mediahelm.md). It asks for work, so nothing on the Mac listens.
A Mac that is switched off or asleep is no fault: others take over its jobs after a minute, or the jobs wait.

```python
from ops_deploy.services.mediahelm_worker import MediahelmWorkerConfig, deploy_mediahelm_worker

cfg = MediahelmWorkerConfig(
    user="worker",
    home="/Users/worker",
    source_path=tree.path,  # the same commit as the intake
    python_version="3.14.10",
    url="http://100.64.0.7:10077",
    secrets=SecretRef("secrets/prod/mediahelm.yml"),
)
deploy_mediahelm_worker(cfg, secrets)  # {"worker_key": ...}
```

## Daemon or agent

| `session` | Runs | |
|---|---|---|
| `daemon` (default) | from the start of the machine, without a login | `/Library/LaunchDaemons` |
| `agent` | while the user is logged in at the screen | `~/Library/LaunchAgents` |

Apple's video encoder decides. The deploy waits until the worker says what it can do and **fails with `offers no video in this session
(daemon)`** if the encoder does not work there. The worker then goes on with images. Set `session="agent"` and deploy again: the job moves,
and the old one is removed. It works in the other direction, too. For `agent` the user has to be logged in during the deploy.

`video_encoder` is never `auto`, because a Mac whose encoder is missing would then quietly compute videos with its processor.

## Configuration (`MediahelmWorkerConfig`)

| Field | Default | Notes |
|---|---|---|
| `user`, `home` | required | an existing account; never root |
| `source_path` | required | a checkout of Mediahelm. The controller sends it, the Mac needs no access to the repository |
| `python_version` | required | a release, installed by uv |
| `url` | required | the intake. `http://` only inside a VPN |
| `session` | `daemon` | see above |
| `video_encoder` | `h264_videotoolbox` | or `libx264` |
| `video_jobs`, `image_jobs` | 1, a quarter of the cores | at the same time, 0 for none |
| `nice` | 10 | priority of everything it starts; the disk gets low priority as well (`LowPriorityIO`) |
| `site_path` | `/opt/apps/mediahelm-worker` | |
| `label`, `log_path` | `de.wersdoerfer.mediahelm-worker`, `/private/var/log/mediahelm-worker/worker.log` | one line for each job, no names or keys |
| `homebrew`, `uv` | `/opt/homebrew`, `/usr/local/bin/uv` | ffmpeg is installed from Homebrew if it is missing |

The secret `worker_key` is the key of this machine. It travels on stdin and is stored in `worker.env`, which only the user can read.

## What a deploy does

It compares the Mac with the configuration, and what the worker last said about its encoder, and does nothing if all agree. Otherwise it stops the worker, which hands its jobs back,
replaces source, packages and files, starts it and waits for its report. A run that broke off is repeated by the next one. It needs root:
a root login, or `--sudo` for a user with a password.

To remove a worker: `launchctl bootout system/<label>` (or `gui/<uid>/<label>`), then delete the property list, `site_path` and the log
directory. Take its name out of `workers` of the intake, and its key is worthless.

Remove the worker like this before you change `label`, `site_path` or `user`, too. A deploy only knows the present values, so the old job would go on
running next to the new one.
