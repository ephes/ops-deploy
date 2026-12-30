# cast_tenants

Podcast hosting: one [cast_hosting](https://github.com/ephes/cast_hosting) site
per customer on one host. All sites share one read-only release of the code;
each has its own Linux user, directory, database, process, route and
certificate. Sites are set up by *orders* that an agent on the host fetches
from the management site. The management site never gets access to the host.

```python
from ops_deploy.services.cast_tenants import CastTenantsConfig, SourceDir, deploy_cast_tenants

cfg = CastTenantsConfig(
    source=SourceDir(path=cast_hosting_checkout, commit="…"),  # full commit ids
    tool=SourceDir(path=ops_deploy_checkout, commit="…"),
    domain="podcasts.example.com",  # sites are <slug>.podcasts.example.com
    agent_url="https://manage.example.com",
    secrets=SecretRef("secrets/prod/podcasts.yml"),
)
deploy_cast_tenants(cfg, secrets)  # agent_token, login_public_key, optionally voxhelm_token and mediahelm_site_secret
```

## Two parts

- **`deploy_cast_tenants`** runs from the controller and prepares the host: the
  release, this package with pyinfra as the *tool*, the settings, the
  `cast-tenants` command and the agent `cast-tenants-agent.service`.
- **`cast-tenants`** runs on the host and is the only thing that touches a site.
  `cast-tenants run` takes one order as JSON on standard input and carries it out
  with pyinfra's local connector. The agent starts the same command for every
  order it fetches, so an order typed by hand and one from the browser do the same.

The agent works on two orders at a time (`--workers`), each in a process of its own.
The management site hands out only one import at a time, so a long import never holds
up a new site. (With a management site that hands out two, the second import waits on
the host and keeps its worker busy.) An import that went silent keeps its turn there
until its time of 15 minutes is over. Locks below `/run` keep them apart, also from an operator and a deploy:

- `cast-tenants-<slug>.lock` for a whole order: nothing else touches the site, not
  even an update, until its import is done.
- `cast-tenants.lock` while the host changes (users, ports, units, routes): sites are
  set up, updated, suspended and removed one after the other.
- `cast-tenants.import.lock` during an import or an [export](#a-whole-site-as-one-file): the disk gets one at a time,
  whoever ordered it.

Every site gets `ACCOUNT_URL`, from which the start page of its CMS links back to the customer's account:
`<agent_url>/dashboard/`. It is the overview of the account, because an order does not say which page there belongs to its
podcast. An existing site gets it with the update of the next deploy.

A deploy that changes the tool, the settings or the token restarts the agent before it
updates the sites. If it stops before that restart, the agent goes on with the old tool and token until the next deploy, which
makes up for it: `/etc/cast-tenants/agent-restart` is there until an agent of the new tool runs. A restart stops the
running orders, and the new agent goes on with them at once: each worker keeps its order in `/var/lib/cast-tenants-agent/<management site>/<id>.json`
while it works on it. The same holds after a crash or a restart of the host. First the
agent reports a step, which starts the 15 minutes of the management site again; if the
order is over there (404, 409), it is dropped, and without an answer the agent waits. When
the result cannot be reported for four minutes, the order goes back too: the site hands it out again. An interrupted import leaves out the episodes that
are there. The update of the sites does not wait for an import that goes on: its order
has brought the site up to date before. A worker without an order asks for one every ten seconds; after an
order it asks again at once. An order that breaks its worker is not kept, and the
management site hands it out again after 15 minutes, three times at most.

| Command | Does |
|---|---|
| `cast-tenants run` | carries out one order from standard input |
| `cast-tenants mode <slug> shared` or `own` | moves a site into its release's parent process or back, see [Shared mode](#shared-mode) |
| `cast-tenants stale` | lists finished sites that another release or other settings were applied to |
| `cast-tenants update` | brings those up to date; goes on after a failure and exits 1 |
| `cast-tenants start` | starts the sites after a boot, see [Many sites at once](#many-sites-at-once) |
| `cast-tenants publish` | publishes on every site what has a date that has come, see [Episodes with a date](#episodes-with-a-date) |
| `cast-tenants transcripts` | goes on with the transcripts that customers ordered; with `<slug>` for one site, see [Transcripts](#transcripts) |
| `cast-tenants conversions` | has the photos and videos of the sites converted by Mediahelm, see [Photos and videos](#photos-and-videos) |
| `cast-tenants snapshot` | lays every finished site out for the backup, see [Backup](#backup-and-restore) |
| `cast-tenants restore` | sets a site up from a copy, as the JSON on standard input says |
| `cast-tenants open-restored [<slug> …]` | opens podcasts for the public that came back closed after the loss of a host; without a name it lists them, see [After the loss of a host](#after-the-loss-of-a-host) |
| `cast-tenants activate <slug>` | makes a copy from a restore an ordinary test site, which publishes what has a date, see [Backup](#backup-and-restore) |
| `cast-tenants export <slug>` | writes the whole site as one file to standard output, see [A whole site as one file](#a-whole-site-as-one-file) |
| `cast-tenants import-package` | sets up a new site from such a file; JSON line and file come on standard input |
| `cast-tenants report` | tells the management site which sites there are, see [The number of a site](#the-number-of-a-site) |
| `cast-tenants status` | writes the report for the monitoring, see [Status](#status-for-the-monitoring) |
| `cast-tenants agent` | fetches and carries out orders; `--once` (one after the other), `--url` and `--token-file` are for tests |

## Orders

```json
{"kind": "create", "slug": "my-podcast", "site_id": "0b0e3a4c-6f0f-4c59-9f57-1d0f2f7f3f55", "title": "My podcast", "language": "en",
 "theme": "bootstrap5", "email": "customer@example.com", "test": true}
```

The fields and the HTTP interface are those of the management site's agent API:
`GET /agent/jobs/next`, `POST /agent/jobs/<id>/steps`, `PUT /agent/jobs/<id>/finish`,
each with a bearer token. Everything in an order is checked again on the host. Mail
addresses follow the rule of Django's `EmailValidator`, which the sites use too: also
`info@bäckerei.de` and `a&b@example.org`, but no quoted names, IP addresses or `localhost`.

- `create` sets the site up. The steps are `account`, `database`, `service` and
  `address`. The last one waits until the site answers over HTTPS with a valid
  certificate.
- `import` does the same and then runs `manage.py import_feed` (`feed_url`, `limit`)
  with the account, memory limit and sandbox of the site. Its progress lines become
  steps.
- `remove` deletes the unit, the route, the account and all files of a site
  (`address`, `service`, `data`). It works only for sites whose record on the host
  says `test`, whatever the order says, and only with the site's mail address.
  Everything else is refused.
- `suspend` closes a site to visitors and keeps all of it (`address`, `service`), `resume`
  brings the same site back (the steps of `create`). Both work for every site, only with the
  site's mail address. See [Suspended sites](#suspended-sites).
- `export` writes the whole site into one file for its owner (`content`, `files`). It works for every site, open or
  suspended, and needs the `id` of the order. See the next section.

Every order may run again. A site that exists keeps its title, theme, language,
port, key, number and `test` mark; an order with another mail address or another `site_id` for the same slug is
refused. A removed site counts as removed when the order comes again.

The messages in steps and results are for customers and name no paths. Details are
in the journal of `cast-tenants-agent.service`.

## The number of a site

A name can mean two sites, one after the other: the name of a removed site is free again, and a backup of the host or of the management site may
bring the former one back. The mail address does not tell them apart for sure. So every site has a random number that never changes, `site_id`. The management site makes it
with the podcast and sends it in every order. On the host it is in the environment file of the site as `PDCST_SITE_ID`, and in each of its backups.

- **An order for another number is refused**, whatever it is, also `remove`. An order without one, typed by hand, counts for the site that is there.
- **The site compares** it with the number in a login link (cast_hosting, `PDCST_SITE_ID`), so nobody gets into the editor of a site that only has the name of theirs.
- **`cast-tenants report`** tells the management site every five minutes which number is at which name (`PUT /agent/sites`,
  `cast-tenants-report.timer`). It shows a podcast there as "being checked" while another site has its name, and tells the operators.
- **The report also has** whether each site is [suspended](#suspended-sites), and the feeds of its podcasts for the podcast apps, which the management site shows
  to the customer. The site itself says where they are (`manage.py feed_addresses` of cast_hosting), because the customer can rename the page of a podcast. There are none
  before the first episode and for a private site. This question takes some seconds of a processor, so a site gets it only after its database has changed
  (`/etc/cast-tenants/feeds.json` has the answers), and all sites together for two minutes at most per report; the others follow with the next one.
- **A site from before there were numbers** gets the one of its podcast as the answer to this report, if the mail address is the same; one that the management site does not know, for example from
  `import-package`, gets one of its own. For that its process restarts once. `cast-tenants update` asks before it begins, so after a deploy it is the restart
  that comes anyway. A management site that does not know the report yet (404) is no error; the numbers come once it does. Until then a site takes every link that is for its address.
  One report spends ten minutes on this at most, and the next one goes on. When it fails for a site, the record says `numbering`, the unit fails, and it is tried again after an hour or with the next update.
- **After a restore** the site has the number of its copy, and a [copy to look at](#a-copy-to-look-at) has a new one. `"replace": true` is refused when the copy is of a former site with the same
  name. A copy without a number leads to `PDCST_SITE_ID=unknown`: no login link opens the site until the next report has brought a number.
- **To let a site take the number of its podcast** although it has another one, because you know that they belong together: delete the line `PDCST_SITE_ID` in
  `/etc/cast-tenants/tenants/<slug>.env` and run `cast-tenants report`.

Log: `journalctl -u cast-tenants-report`.

## A whole site as one file

`manage.py export_site` of cast_hosting writes a site into one file, the package, and `import_site` puts it into another site.
What is in it is described in cast_hosting's `docs/site-package.md`. Here is what the host does around it.

**The order `export`** comes from the management site when an owner asks for it. The command runs with the account, limits and
sandbox of the site and may, besides the site's own directory, only write to `/srv/cast-tenants/packages/<slug>`. A suspended site stays closed.

- Earlier exports of the site go first, so there is one package per site at most, `<id of the order>.zip`. Beside it `<id>.notes` keeps
  what the owner should know, for example that files are missing. If both are there for this very order (its result did not
  arrive), the order succeeds at once with the same notes. A file without them is made again.
- When the command has ended, the file belongs to root and the group `cast-packages`. No account of a site can read it.
- An interrupted export starts again from the beginning, and what it had written goes first.
- A site whose last update failed is brought up to date before, because the command belongs to the installed release.

**The owner fetches it** at `https://<slug>.<domain>/pdcst-export/?token=…`, with the certificate of the site. A route
with a higher priority leads there, also while the site is suspended, to `cast-tenants-packages.service`
(`files/send_package.py`). systemd starts it with the first request; its port is the one two below `port_base`. It runs with an account of its own
(`DynamicUser`), reads nothing but the packages, and the kernel sends the file, so the memory does not grow with its size.

- The token is signed with the login key (Ed25519) and holds `aud` (that address, so it is worth nothing for the login or
  another site), `export` (the id of the order), `iat` and `exp` (an hour later at most). A download that has begun may
  last longer, and one that broke off can go on (`Range`, `If-Range`).
- 403 for a missing, wrong or old token, 404 when the file is gone, both as a short page in German and English.
- Neither Traefik nor the service writes a log line, because the address holds the token.
- At most 32 downloads at the same time on one host.

**Seven days.** systemd-tmpfiles removes a file that is older than seven days and an hour
(`/etc/tmpfiles.d/cast-tenants.conf`). Its timer runs once a day, so it is gone after eight days and an hour at the latest.
`remove` deletes the packages of a test site at once.

**Backup and disk.** The directory is outside those of the sites, so no backup has it; a package can be made again at
any time. It counts for the free space (`$.disk`): plan for one more copy of the media of each site that is exported within a week.
The commands stop when less than 5 GB would be left.

**By hand**, as root on the host:

```sh
cast-tenants export my-podcast > my-podcast.zip
{ echo '{"slug": "new-podcast", "email": "customer@example.com", "size": '$(stat -c %s my-podcast.zip)'}'; cat my-podcast.zip; } \
  | cast-tenants import-package
```

The export leaves the owner's file alone and nothing of its own on the host. The import creates the account and the database of
a new site, with the title, language, time zone and theme from the package, then checks the whole package
(`import_site --check`), imports it, and only then opens the site:

- **Nobody can reach the site before the package is in.** The files of a package get to their places before the rows that say
  which of them belong to a draft, and a file without a row is public. So until then the site has no service, no route, no
  certificate, no episodes with a date and no backup. Its record says `importing`, which outlives a restart, and
  updates leave it alone. All orders but `remove` are refused.
- **A site that exists is never overwritten**, the command refuses.
- A file that is no package, is not complete or finds too little space is refused before there is a site.
- **When the check or the import fails or is interrupted, the closed site is left over**, without content or with a part of it.
  The same command with the same mail address removes it and begins again, also with another package. The order `remove`
  takes it away for good, because the record says `test` until the import has succeeded. The error says so. The received file is gone, except after `SIGKILL` or a power cut; then both of them take it, too.
- **When the content is in, but the site does not open** (for example without a certificate), it is a site like every other: the
  order `create` or the next update goes on, and the content stays.
- With `"test": true` it stays a test site, which can be removed later on.
- **Pictures of the new site are loaded in full size at first**, because a package has no scaled ones. This makes them, with the
  `port` from the site's record and the `release` from `/etc/cast-tenants/config.json`:

  ```sh
  cd /srv/cast-tenants/releases/<release> && runuser -u cast-<port> -- sh -c \
    'set -a; . /etc/cast-tenants/tenants/<slug>.env; umask 077; exec .venv/bin/python manage.py sync_renditions'
  ```
- Customers cannot import a package themselves.

A site has the time zone `Europe/Berlin` unless its package had another one.

## Suspended sites

For a customer who has left or does not pay. `suspend` and `resume` are orders like the others, so the management
site sends them, or an operator types them (`cast-tenants run`). The `suspended` mark in the site's record on the host decides from
then on, and whatever reads the record keeps to it.

**What visitors get.** Every address of the site, feed, audio and login links included, answers with a short notice
in German and English that says only that the podcast is currently unavailable. Not even its name is on it: a private site
shows that to nobody, and only its database knows whether it is private. The status is 503 with `Retry-After: 3600`:

- 404, 410 or a redirect would say something about the address that is not true. After a 410 or a permanent redirect
  podcast apps drop the feed or replace its address for good. A 503 means "later": apps keep the subscription and ask again.
- A 200 would be a broken feed, and search engines would take the notice for the page.
- An hour, so that apps that heed it see a resumed podcast after an hour at the latest. What a directory
  does with a feed that is away for months is its own decision.

The route stays with its names and its certificate, which Traefik goes on renewing. It leads to
`cast-tenants-busy.service`, which reads nothing of a request but its method, its path and the address that was asked for.

**What editors get.** Below `/cms/` the notice, with the same status, says why: the plan is over and nothing has been deleted.
Whoever has just saved something reads that it is not saved yet and how to keep it: leave the tab open and reload it after
`resume`, then the browser sends the form again (tried in Chromium and WebKit). Going back loses it, because the browser may
keep no page of the CMS, and so does a new sign-in before the reload, also with "Open the editor" in the account: Django then
refuses the old form. If the management site has a public address (`agent_url` with `https`), the notice links to the
customer's account there, in a new tab. Traefik passes on the address that was asked for as `X-Replaced-Path`. Anybody can read this
page, so it says nothing about the podcast or the customer. It speaks of a plan also when an operator has suspended the site
for another reason.

**What happens on the host.** The route changes first, then the site's process ends: its own service is removed, or its
record in the parent process. An import of the site is waited for. Account, port, database, media, secret key and
certificate stay. No order leads from here to a deletion: `remove` refuses a suspended site, also a test site, and so do
`create` and `import`. `resume` is the only way on. Until the site answers again, visitors see the notice.

**It stays suspended:**

| | |
|---|---|
| after a restart of the host | there is no unit and no record in a parent process that could start it |
| after a deploy, `cast-tenants update` | the site gets the new settings and the migrations of its database at once, together with all others, but is not started |
| after `cast-tenants mode` | the new mode counts from `resume` on |
| after a restore | a copy of a suspended site is suspended, also under another name; `"replace": true` leaves an existing site as it is, open or suspended |

Migrating with every update and not only with `resume` has three reasons: a migration that fails shows during the deploy, when somebody
is there to look, and not when the customer comes back; no site skips releases whose migrations have been put together
or taken out since; and the commands of the installed release work on the database at any time.

**Commands for a suspended site.** Release, account, environment file and database fit together, so `manage.py` commands of the
release run as for every other site, for example an [export](#a-whole-site-as-one-file) (`site.manage_command` has the account and
the environment).
Take the locks of the site and of the host, as `publish` does with the latter.

**Episodes with a date.** Nothing goes online or offline while a site is suspended. What became due in the meantime is made up for by the
first run after `resume`, within a minute, as after an outage: the episodes appear with the date of their plan.
Dates that are still to come are kept as they are. Whoever offers `resume` should say so beforehand, because the customer cannot
change the plan while the site is suspended.

**Transcripts.** Nothing is ordered or uploaded while a site is suspended. An order that was open goes on after `resume`.

**Photos and videos.** The site sends nothing to Mediahelm: `suspend` ends the run at work, and none starts. What was open goes on after `resume`; what Mediahelm
has deleted meanwhile is sent again.

**Backup and monitoring.** A suspended site is in every backup, and `$.backup.old` watches it. It is never in `$.sites.down`,
`$.feeds.broken` or `$.schedule.late`; `$.sites.suspended` is the number of these sites.

Both orders may run again and may be interrupted: the record changes first, and what stopped half-way is finished by the same order or by
the next deploy. A site whose last update failed can be suspended, too; the update stays owed. A `resume` that fails leaves
the notice up and the site owed to the next deploy, and the monitoring reports it.

A backup knows only what was suspended when it was made. So a site that came back from an older one under its own name (a lost host) may be open
although it was suspended since, or the other way round. `cast-tenants report` tells the management site every five minutes which sites are suspended according to their records, and
the management site sends `suspend` or `resume` again where that is not right. Without such a management site do it by hand.

## Episodes with a date

Customers can give an episode a date for its publication, and one for its end. Wagtail then waits for its command
`publish_scheduled`. `cast-tenants-publish.timer` starts `cast-tenants publish` every minute. It goes
through the records of all finished sites, in both modes, so there is nothing to set up for a new site.

- **It is cheap:** the command of Wagtail needs about three seconds of a processor to load, for each site. So the
  account of the site first asks its database whether a date has come (`files/schedule_due.py`). If this question
  fails, for example because a new Wagtail has other tables, the command runs anyway.
- **Nothing is lost:** what became due while the timer or the host was down is published by the next run.
- It waits while another command changes the host, and the other way round. An import does not hold it up.
- A copy that a [restore](#backup-and-restore) has set up under another name publishes nothing.
- A site that fails does not stop the others and is tried again a minute later. `$.schedule.late` in the
  [status](#status-for-the-monitoring) names it, and says so when there was no run for 15 minutes.
- Log: `journalctl -u cast-tenants-publish`.

## Transcripts

With `voxhelm` in the configuration and the secret `voxhelm_token` the page of an episode in the CMS has the button "Generate transcript", and
[Voxhelm](https://github.com/ephes/voxhelm) makes it. All sites share the one key. Without the secret, or with a cast_hosting from before
`run_transcripts`, there is no button, and everything else works. What happens on the site is described in cast_hosting's
`docs/deployment.md` ("Transcripts"); here is what the host does.

**Access.** Each site gets address, key, model, priority and its limits for a day in its environment file, which only root and the
site can read. The key is on no command line, in no log and in no backup. Another key, address or limit reaches the existing sites with the update
of the deploy, which restarts them one after the other.

**The work.** A click only writes a line into the site's database. `cast-tenants-transcripts.timer` starts `cast-tenants transcripts`
every minute. The account of each site asks its database whether there is something to do (`files/transcripts_due.py`), which
takes milliseconds. A site that has something gets a unit of its own, `cast-transcripts-<slug>.service`, and in it one run of `manage.py run_transcripts` with
the account, limits and sandbox of the site. It is the same for a site with a service of its own and one in shared mode.

- **A long upload holds up nobody else.** Four sites work at the same time, those that have waited the longest first. A run may take 30 minutes.
- **An upload is not cut off.** The run holds the lock of its site. So an update by a deploy, `suspend`, `remove`, `restore` and every other order for this site
  wait for its end, normally seconds, 30 minutes at worst. The deploy says for which site it waits. To go on at once,
  `systemctl stop cast-transcripts-<slug>`: the next run begins the upload again; after three stops the customer has to.
  A waiting order keeps one of the agent's two workers, so with an import in the other one the orders of all customers wait, too.
  A backup neither waits nor disturbs. After a restart of the host the upload begins again by itself.
- **Nothing starts** on a suspended site, a [copy to look at](#a-copy-to-look-at), a site that waits for its update, and while an import, an export
  or another order works on the site. The next look is a minute later.
- **Limits:** `transcripts_per_day` and `hours_per_day` for each site, `transcripts_per_day_all_sites` for the host. When the last one
  is reached, runs only look after what Voxhelm has already (`--no-new`), and the page says that it goes on tomorrow at the latest. The day
  begins at midnight in `Europe/Berlin`. Runs at work count as one transcript each, so the limit is never exceeded, but an order
  may wait an hour although one place was left.
- **A proxy before Voxhelm needs time for uploads.** Traefik ends a request after 60 seconds unless its entry point has a longer `readTimeout`, and then
  a long recording never arrives. An address in the tailnet, straight to Voxhelm, avoids that.
- **Voxhelm is not there:** the order waits, and the page says so. That is no message of the monitoring here.
- `$.transcripts.late` in the [status](#status-for-the-monitoring) names a site whose order has waited 30 minutes for a run, and says so when nobody
  has looked for 15 minutes.
- Log: `journalctl -u 'cast-transcripts-*'` for the runs, `journalctl -u cast-tenants-transcripts` for the look at all sites.

## Photos and videos

With `mediahelm` in the configuration and the secret `mediahelm_site_secret` a [Mediahelm](mediahelm.md) makes the sizes of all photos and converts videos, never the
process that answers the visitors. Without the secret, or with a cast_hosting from before `run_conversions`, the sites scale photos themselves as before. What
happens on the site is described in cast_hosting's `docs/deployment.md` ("Photos and videos"); here is what the host does.

**What leaves the host.** The whole original of every photo and video that somebody uploads, also on private sites and in drafts, with everything that the camera has
written into it. (The sites remove the place from photos when they are uploaded, but not from videos.) It goes over `https` to `api_base` and from there to the computer that converts it. Mediahelm deletes the original
once it is converted and the results when the site has them, after a day at the latest. It learns the number of the site, but neither its name nor its address
or its customer. The results are files of the site like all others, so a private site shows them only to those whom it lets in.

**A key for each site.** For Mediahelm the site is `<group>.<number>`, and its key is this name with a signature (HMAC-SHA-256) by the
[secret of the group](mediahelm.md#groups-of-sites). `cast-tenants` derives it whenever it writes the environment of a site, from the
[number](#the-number-of-a-site) that goes into the same file. So a new site has its key at once, and a site whose number changes gets another key. A site without a number, or
with `unknown`, has none and scales its photos itself until it gets one. The secret is in a file that only root reads; a site gets nothing but its own key, which is on no
command line, in no log and in no backup. Another secret, group or address reaches the existing sites with the update of the deploy, which restarts them one after the other.

**The work.** An upload only writes lines into the site's database. `cast-tenants-conversions.timer` starts `cast-tenants conversions` three times a minute, and
the account of each site asks its database whether something is due (`files/conversions_due.py`). A site that has something gets a unit of its own,
`cast-conversions-<slug>.service`, with one run of `manage.py run_conversions`. It is the same for a site with a service of its own and one in shared mode. A site at rest
costs a few milliseconds for the question, no memory, and sends nothing.

- **The website notices little.** The run has the account and the sandbox of the site, but 512 MB of its own and a lower priority. When it fails or reaches its limit,
  the site goes on. Four sites work at the same time, those that have waited the longest first.
- **It ends when nothing is due soon.** While Mediahelm works on a photo it waits, normally some seconds. For a long video, or while Mediahelm is away, django-cast looks
  again less and less often, every two minutes at most, and each look is a short run.
- **Nothing waits for it.** Unlike a run for transcripts it does not hold the lock of the site. An update, `suspend`, `remove` and `restore` stop it, which takes up to 30 seconds, and what it
  had not finished goes on later. Nothing starts on a suspended or unfinished site or one that waits for its update.
- **A [copy to look at](#a-copy-to-look-at)** has a number and a key of its own. The photos that somebody looks at there are converted like everywhere, or the website would have to.
- **After a restore** the orders in the database of the copy are thrown away before the site starts: they belong to files that the site from the time of the backup
  has sent. A photo that lacks a size is ordered again when somebody opens a page with it. A video that waited for its conversion at the time of the backup is not: visitors get
  it as it was uploaded, and its page in the CMS says "waiting" until somebody cancels the conversion there and starts it again.
- **Mediahelm is not there, or full** (all sites of a group share its `group_max_bytes`): uploading and publishing go on, visitors see the original meanwhile,
  and the orders wait.
- `$.conversions.late` in the [status](#status-for-the-monitoring) names a site when a photo or video has waited six hours for Mediahelm (counted from the first look at it, also after
  `resume` or a restart of the host), when something was due for 30 minutes and no run came, and says so when nobody has looked for 15 minutes.
- Log: `journalctl -u 'cast-conversions-*'` for the runs, `journalctl -u cast-tenants-conversions` for the look at all sites.

## Backup and restore

The backup runner `cast_tenants_backup.py.j2` ([echoport_runner](echoport_runner.md)) runs
on the Echoport host and has no list of customers: a new site is in the next backup.

1. It starts `cast-tenants-snapshot.service`. For each finished site the site's own
   account writes a consistent copy of the database and hard links to all other files
   below `/srv/cast-tenants/export/<slug>`; then the directory becomes root's. Nothing
   stops, and no media file is copied. Only new or changed files are read.
2. It fetches databases, records and lists of files, and of the media only what the
   bucket does not have yet. Files are stored by their SHA-256 as
   `current/objects/<slug>/<sha256>`.
3. It stores `<timestamp>/<slug>.tar.gz` per site (database, record, Django secret key,
   list of files) and `manifest.json` last.

**Stored files stay readable.** The bucket shows the name and size of a stored file, not whether its content is still right. So each
run also reads a part of the stored files and compares them with their SHA-256: every file has its hour of the week, and a run takes the
hours since the last backup, 24 at most. Each file is read once a week, whether the backup runs every day or every hour, and an hourly run reads less than a hundredth.

- A damaged file is replaced with the one from the host. The final message has a `WARNING`, and the older backups are whole again.
- If the host does not have it any more and a kept backup names it, that backup cannot be restored. The run stores its own
  backup, then **fails** and says which backups of which site are concerned. So do the runs of the next six hours, because
  a monitoring of an hourly backup may forgive a single failed run; then it is quiet until the file's hour a week later. A second copy of
  the bucket may still have the file. "This run has no copy of the site" means that the copy of a site failed or the site is gone: if it is
  there, its next copy within those six hours replaces the file, a later one only when the file's hour comes again. When nobody has it, delete `current/objects/<slug>/<sha256>` to end the message; the names are
  below `damaged` in the `manifest.json` of these runs. The backups named can still not be restored then.

A site whose copy fails, takes longer than 25 minutes or needs more than 1 GB of memory is left out, the others are backed up, and the status report
names it when its last good copy is older than three hours. So the backup has to run every hour; with a longer
interval `$.backup.old` reports all sites between two runs. The host needs `rsync`, and its
command guard has to allow the unit and the two directories `export` and `incoming`
(owner `cast-restore`, which only owns `incoming`).

**Deleted meanwhile.** An editor may delete a picture after the database was copied and before its file has a link. The copy
would name a file that it does not have. So the snapshot looks up in the copied database which files the site needs. What
these are, it asks the installed release once in each run (all file fields of its models). When one is not there:

- It copies this site again, a second later. The database no longer names a file that was deleted, and the copy is whole.
- When files go on disappearing, it stops after five times and the site has no copy in this run. The backups before stay,
  and `$.backup.old` reports the site after three hours.
- A file that the database still names is lost: something else than the site has deleted it. The copy is made all the
  same. The journal of `cast-tenants-snapshot.service` names the first lost file, and `$.backup.incomplete` the site, for 24 hours. An earlier backup may
  have the file; bring it back, or delete its entry in the CMS. Later runs know the lost files
  (`/etc/cast-tenants/missing-files.json`) and do not copy the site a second time because of them.
- What the first copy of a site lacks is only in the journal and in that file: it was never in a backup, for example because a
  package came without it.

**Restored meanwhile.** `"replace": true` puts another directory in the place of the site's. When that happens during the copy,
the database would be from before and the files from after it. The snapshot notices the other directory and copies
this site again, at most three times. Neither waits for the other, and an import goes on beside the backup as before.

**Unfinished files** must not be in the copy: the runner compares every file with its SHA-256, and
one that grows meanwhile fails the backup of all sites. So the snapshot leaves out, directly below the site's
directory (`DATA_DIR`):

- **`tmp/`, the place for everything unfinished** of the site itself. ([Packages](#a-whole-site-as-one-file) are elsewhere.) It is on the same file system as the media, so a finished file can be moved to its
  place without being copied (the site cannot do that from its `/tmp`), and no address of the site leads
  there. Whoever needs it creates it with the site's account and mode `0700`, and removes its files afterwards; nothing else cleans up, except in `tmp/unfinished`.
- **`tmp/unfinished/`** has the uploads above 2.5 MB until they are complete (cast_hosting with `hosting/unfinished.py`). The site's `/tmp` is no place for them: on many hosts `/tmp` is in memory and
  counts for `memory_max`. What a killed process has left in this directory goes at the next start of the site.
- What cast_hosting's commands use themselves: `import.tmp`, `import-site/`, `export-site/` and their locks. A
  new name there needs an entry in `SKIP` (`files/snapshot_site.py`), or better goes below `tmp/`.
- `cache/` and `upload-locks/`.

An upload above 2.5 MB is moved to its final place below `media/` or `private-media/` when it is complete. A smaller one and what the site makes itself are written there: Django locks the file
until it is complete, and the snapshot leaves out new files with such a lock; the next backup has them.

A retention that deletes old `<timestamp>` prefixes never touches `current/`: files that
no backup names any more stay there. Delete `current/objects/<slug>/` by hand when a
customer has left and the last backup with the site is gone.

To restore, the runner's script checks one site's copy and uploads it
(`--list SITE`, `--fetch SITE --as NAME [--run TIMESTAMP]`); then `cast-tenants restore`
reads `{"source": NAME, "slug": SLUG, "replace": false}`. The upload is gone afterwards, also when the restore is refused. If the
restore never begins because the connection broke, the daily run of systemd-tmpfiles removes the upload once it is a day old.

- **A free name:** a new site with the content of the copy. With the name of the original
  it gets its record back and does not count against `new_names_per_week`, so a
  lost host gets all its sites back at once (below the same `domain`: another one needs new certificates); with another name it is a
  [copy to look at](#a-copy-to-look-at).
- **An existing name** is refused. With `"replace": true` a site goes back to its own
  copy, and only to one of the same customer and with the same [number](#the-number-of-a-site): it stops, its files move to `/srv/cast-tenants/replaced/<slug>-<time>` and stay
  there until somebody deletes them. The new directory is prepared beside the site before it stops, and then takes the place of the
  present one as a whole. When this breaks off (a full disk, a lost connection), the former files come back and the site
  starts again. After a hard stop the record still says `replacing`: the next update or order looks which files
  are in place, the former or the new ones, always all of them, and goes on with those. A site without any files is never set up as an empty one.

Should the set-up fail after the data is in place, `cast-tenants update` or the next deploy goes on from there and keeps the data. So does a
`create` order for the site, or `suspend` for a suspended one. Move a copy only to a release that is at least as new.

### Who was let in at the time of the backup

A copy knows nothing of what changed after it: a site that is private now may be public in it, and it has the guests, devices, personal links
and accesses for programs that were removed since (cast_hosting, `docs/deployment.md`, "A private site"). So every restore shuts them out before the
site answers, whether it replaces a site, brings back a lost one or sets up a copy to look at, and also when the site is suspended:

1. **What was the site at last?** Read from the site itself, after it has stopped and before its files are exchanged; for a copy to look at, from
   the original beside it. The answer is in the record as `restored`: `private`, `public` or `unknown`.
2. The copy takes its place and is migrated. Then `manage.py close_restored_site` of cast_hosting runs, with `--private` for `private` and `unknown`, and
   `manage.py switch_off_restored_accounts`, which leaves only the account of the owner switched on.
3. The site gets a new Django key. Then `restored` goes, and the site starts.

| The site was at last | In the copy | After the restore |
|---|---|---|
| private | anything | private |
| public | never private | public, nothing is closed |
| public | private, or once private | private |
| unknown: the host or its database is lost | from before private sites | public |
| unknown | with the tables for private sites | private, also a podcast for the public, until [somebody opens it](#after-the-loss-of-a-host) |

**What people notice.** After every restore, everybody signs in to the CMS again, and every program needs a new access: Wagtail binds the tokens
and Django the sessions to the key. The list in the CMS still shows the old accesses as if they worked; revoke them there. When the
site is private, nobody is let in, and the link for the family is a new one; the names of the guests are still there. The command says on standard error
what the site was in the backup and when that was made, and why it is closed. **To open it again**, sign in to its CMS and use Settings > Private site, or see
[After the loss of a host](#after-the-loss-of-a-host).

**When it breaks off** the record still has `restored`. Until the steps above are done nothing starts or opens the site: no update, order, `resume`, timer or
restart of the host (its unit is disabled), and nothing exports it. The next update or order does them first. `$.sites.down` reports the site meanwhile.
If a lost site has no files yet ("The files of this podcast are not there."), do the same restore again, now with `"replace": true`: the name exists.

**The accounts of the CMS** are those of the backup, also of people who were removed since. So all of them are switched off but the owner's: the oldest
superuser account that was active in the backup, the one that the login from the management site opens. Tell the owner after a restore:

- The others cannot sign in at first. Under Settings > Users the owner sets "Active" again for those who still belong there, and deletes the rest. Their passwords are those of the backup.
- The owner's own password is the one of the time of the backup, too. If it was changed since because somebody else knew it, change it again. "Open the
  editor" on the management site works without it, and so does the mail for a new password.

**A cast_hosting without `switch_off_restored_accounts`** cannot finish a restore. `"replace": true` is refused before the site stops, and a site with a free
name stays closed until a deploy brings a cast_hosting with the command.

### After the loss of a host

Nobody can tell what the sites were at last, so all of them come back private, podcasts for the public too. For those the operator does not
have to wait until every owner has signed in. First restore all sites. Then

```
cast-tenants open-restored                        # which sites are closed only for this reason, with the time of their backup
cast-tenants open-restored site-one site-two      # open those that you know to be for the public
```

A site opens at once, without a restart, and is again one that never was private, also in its next backup. The command says for each site what it did, goes on after
one that it refuses, and then exits 1. It refuses, whatever you say:

- a site that was private in its backup, or once before: the row of cast_hosting's switch is there from its first use on. Also one whose backup was made
  while a restore had not come to its end, or that has another trace of having been private on this host;
- a site in whose CMS somebody has signed in since the backup: they have seen that it is closed, and may want it so. They open it themselves;
- a site whose restore has not come to its end: `cast-tenants update` first;
- every site that was not closed for this reason. A second restore of the same site finds it closed and leaves it so: open it before, or let its owner do it.

Nobody can tell whether an owner made the site private after the backup was made. So name only podcasts that you know, for example from a podcast app or a directory.
Devices, personal links, sessions and accesses for programs from the backup stay invalid, also when the site is private again later.
`/etc/cast-tenants/never-private.json` has the sites that can be opened.

### A copy to look at

A site that comes back under another name is a second site with the content of the backup, beside the original. Nobody from the backup
[gets in](#who-was-let-in-at-the-time-of-the-backup), and when the original is private, it is, too. It counts as
a test site and has a key of its own, and its record says `check_copy`. Its dates are as old as the backup, and what
was called off in the original since then would go online. So:

- **Nothing goes online on it by itself.** `cast-tenants publish` passes it by: no episode goes online, and none offline. This stays so after an
  update, after `suspend` and `resume`, and when the copy itself comes back from a backup. An editor who signs in can still publish by hand.
- **It can neither send mail nor order transcripts**: its environment has neither a mail server (no site has one at present) nor access
  to Voxhelm, and no run works on it, also when the backup has an open order.
  Whoever adds a mail server, or a timer that works on the sites, has to leave out the records with `check_copy`; a test keeps watch over the environment.
- **It scales photos like every site**, with a [key for Mediahelm](#photos-and-videos) of its own. Only what somebody looks at is ordered; the orders of the original are gone.
- **It can always go:** the order `remove` with the site's mail address takes it away, also when it is suspended because
  the original was. A copy of a suspended site is suspended at first; `resume` opens it, still without publishing.
- **Only `cast-tenants activate <slug>`** makes it an ordinary test site; it restarts with the environment of one. Everything that is
  overdue is published within a minute, and an open order for a transcript goes on. If it fails, the site is no copy any more, and `cast-tenants update` or the next deploy finishes it.

What the original had online at the time of the backup is online in the copy of a public site as well, at another address that search engines do not index.

## Status for the monitoring

`cast-tenants-status.timer` writes `/var/lib/cast-tenants-status/status.json` every five
minutes. New sites are in it by their record. Each text is empty while all is well and
otherwise names up to ten sites, so fifty dead sites are one entry:

| Path | Not empty when |
|---|---|
| `$.sites.down` | the start page does not answer over the public address, or `/health/` of a private site, whose start page refuses strangers (not for suspended sites) |
| `$.feeds.broken` | the site answers, but the feed of one of its podcasts is no feed or its newest audio does not arrive |
| `$.orders.stuck` | orders are open and nothing happened for 30 minutes, the oldest is older than 6 hours, or the management site does not answer |
| `$.backup.old` | the last good copy of a site is older than three hours |
| `$.backup.incomplete` | a site has lost a file in the last 24 hours that its database still names, see [Backup](#backup-and-restore) |
| `$.schedule.late` | an episode with a date did not go online on time, or nobody looked at the dates for 15 minutes |
| `$.transcripts.late` | an ordered transcript has waited 30 minutes for a run, or nobody looked for orders for 15 minutes, see [Transcripts](#transcripts) |
| `$.conversions.late` | a photo or video has waited 6 hours for Mediahelm or 30 minutes for a run, or nobody looked for 15 minutes, see [Photos and videos](#photos-and-videos) |

Which podcasts a site has and whether it is private, `cast-tenants publish` asks its database every minute (public podcasts only) and
writes to `/run/cast-tenants-publish.json`. So a podcast may have any address, and a site with only a blog or a private one has no feed to check.
A site that was closed within the last minute may be in one report as down.
The feeds of a new or resumed site are checked from the next minute on. When the question fails, the podcast is expected at `/show/`.

`$.backup.old` is about the copy on the host. Whether it reached the bucket only Echoport
knows: watch the age of the target's last run there as well.

`$.sites.total`, `$.sites.suspended` (part of the total), `$.disk.used_percent` and `$.disk.free_gb` are numbers. What fails is looked at again
after 20 seconds. With `status=StatusEndpointConfig(port=…)` metrics-httpd serves the
report in the tailnet with a password and adds `$.meta.age_seconds`; taking `status` out
again leaves `cast-tenants-status-endpoint.service` running until you disable it.

## Shared mode

A site normally has a service of its own. `cast-tenants mode <slug> shared` moves it into the
parent process of its release instead (cast_hosting's `packages/django-shared-parent`, whose
README says what a taken-over site cannot do): the site is a copy of a warm process, needs a
fraction of the memory, sleeps after `shared_idle` seconds without a visitor and wakes in well
under a second. `cast-tenants mode <slug> own` moves it back. User, directory, port, address,
imports and backups stay the same, and both modes run side by side. New sites start with a
service of their own.

- `cast-parent@<commit>.service` runs only while its release has sites in shared mode. Its sites are
  the records in `/etc/cast-tenants/parents/<commit>/<port>.json`.
- **Changing the mode** interrupts the site for less than a second into shared mode, and for the
  start of its service (some seconds) back. If the site does not answer in the new mode, it goes
  back by itself and the command exits 1.
- **An update** starts the parent of the new release first, then moves site by site without turning
  a visitor away (`net.ipv4.tcp_migrate_req` is set for that). The parent without sites stops.
- **The parent restarts or crashes:** systemd keeps the ports open, visitors wait some seconds. This
  concerns all sites of the parent.
- At most `shared_max_awake` sites of a parent run at the same time; in the worst case each takes
  `memory_max`. During an update there are two parents for a while.
- Logs: `journalctl -t cast-<port>` for a site, `journalctl -u 'cast-parent@*'` for the parents.

- More visited sites than places wait in turn for a place. Whoever waits longer than ten seconds gets
  a 503 with `Retry-After` from the parent (needs a cast_hosting with `--patience`). Listeners who load audio
  keep the place of their site, so choose `shared_max_awake` above the number of sites that have listeners at
  the same moment: with fewer places the other sites show only the 503 while the listeners stay. An awake site takes
  30 to 50 MB, `memory_max` at worst, so 60 places fit a host with 4 GB, and 200 took 8 GB.

## Many sites at once

Nothing here computes the pages of all sites in advance: each visitor's page is rendered when it is asked for, and
the processors are shared equally among the sites. What needs an order is the start of the processes:

- **After a boot** `cast-tenants-start.service` runs `cast-tenants start`: it starts the sites with a service of
  their own, as many at once as there are processors, and goes on with the next one when a site answers. All at once
  would take a little longer, and no site would answer before nearly all have loaded. Their units belong to
  `cast-tenants.target`, not to `multi-user.target`; when the command has ended, also with an error, systemd starts
  that target and with it every site that is not running. The parents of sites in shared mode start by themselves.
- **An update** goes site by site (`cast-tenants update`), also with hundreds of them.
- **A site that does not answer** (it still waits for its start, restarts or is broken) shows a page with status 503 and
  `Retry-After: 5` instead of a 502. Traefik takes it from `cast-tenants-busy.service`, a small server that systemd starts
  with the first visitor who needs it; `cast-tenants-busy.socket` holds its port, the one below `port_base`. Here it gets
  neither cookies nor other headers of the visitor. The same server has the notices of [suspended sites](#suspended-sites). The page does not reload by itself, because
  whoever sent a form would lose it.
- **An answer that takes longer than two minutes** after the end of the request ends with the same page.
  For the upload itself the limit is Traefik's `readTimeout` of the entry point
  ([`https_read_timeout_seconds`](../traefik.md#deploy_traefik)), as before.
- **Nobody takes the port of a site that is still down.** A service of its own may only open the port of its site
  (`SocketBindAllow`), like a copy of the parent process.

## Files

| Path | Content |
|---|---|
| `/srv/cast-tenants/releases/<commit>` | code, virtual environment and static files, root's and never changed once complete |
| `/srv/cast-tenants/tools/<commit>` | this package with its locked dependencies |
| `/srv/cast-tenants/sites/<slug>` | home of the site, `0700`: database, media, cache |
| `/srv/cast-tenants/releases/<commit>/template-site` | an empty site; the parent process warms up with a copy of it |
| `/etc/cast-tenants/parents/<commit>/<port>.json` | sites in shared mode: user, directory and environment file, root's alone |
| `/etc/traefik/dynamic/cast-tenants-busy.yml` | what the routes of all sites share: the page for a site that does not answer, the notices of a suspended one, the longest wait |
| `/etc/cast-tenants/agent-restart` | only while a deploy owes the agent a restart |
| `/etc/cast-tenants/config.json` | `HostSettings`: domain, commits, limits |
| `/etc/cast-tenants/tenants/<slug>.json` | record of the site, written first and removed last |
| `/etc/cast-tenants/tenants/<slug>.env` | its environment with its Django key and its number, `0640`, readable by the site only |
| `/etc/cast-tenants/voxhelm-token` | the key for Voxhelm, root's alone; only there with the secret `voxhelm_token` |
| `/etc/cast-tenants/mediahelm-site-secret` | the secret from which the key of each site for Mediahelm follows, root's alone; only there with the secret `mediahelm_site_secret` |
| `/srv/cast-tenants/packages/<slug>` | the package of a site for its owner and the notes about it, for seven days; in no backup |
| `/etc/tmpfiles.d/cast-tenants.conf` | removes old packages and forgotten uploads for a restore |
| `/srv/cast-tenants/export`, `incoming`, `replaced` | the last copy of each site, uploads for a restore, files of replaced sites |
| `/var/lib/cast-tenants-agent/<management site>/<id>.json` | orders the agent works on, root's alone |
| `/run/cast-tenants-publish.json` | time of the last `cast-tenants publish`, the sites that failed, the podcasts of each site and the private sites |
| `/run/cast-tenants-transcripts.json` | time of the last `cast-tenants transcripts` and the sites whose orders do not go on |
| `/run/cast-tenants-conversions.json` | the same for `cast-tenants conversions`, and the oldest open order of each site |
| `/etc/cast-tenants/backups.json` | time of each site's last good copy |
| `/etc/cast-tenants/never-private.json` | sites that a restore has closed though they never were private in their backup, with the time of that backup, see [After the loss of a host](#after-the-loss-of-a-host) |
| `/etc/cast-tenants/feeds.json` | the published feeds of each site as it said last, for the report to the management site |
| `/etc/cast-tenants/missing-files.json` | for each site the files that its database names and that are lost, with the time when that was noticed (0: from its first copy on) |
| `/etc/cast-tenants/names.json` | names with their first certificate order; a name that came back on a new host has a date a week before its return |

Old releases and tools stay in place; delete them by hand when no unit names them.

The Django secret key of a site is made on the host. The backup of the site has a copy, so
whoever can read the bucket can also read keys, databases and private media. A restore makes a new one. The agent's
token is root's. The private half of the login key is not on this host's side at all:
sites only know the public one.

## Decisions

- **SQLite** instead of PostgreSQL: a site's data is one directory, so there is no
  shared server to protect, no password to hand out, and a removal is complete.
  cast_hosting sets WAL and `BEGIN IMMEDIATE` itself. With one process per site
  there is one writer anyway.
- **Media in the site's directory**: a shared bucket would give every site a key that
  opens the files of all others.
- **One certificate per name** over the resolver of the host's Traefik. Traefik keeps
  the certificate of a removed site, so the same test name costs nothing the next
  time. New names are counted: more than `new_names_per_week` (40) in seven days are
  refused, because Let's Encrypt stops at 50 per registered domain, other names of
  the domain included. A wildcard needs a DNS challenge in Traefik's static
  configuration.
- **One process with four threads and 768 MB** per site. The site serves its audio
  itself, but a download does not keep a thread: the worker class in the release's
  `gunicorn.conf.py` sends files in the background. A web server for all sites would
  have to read every customer's files, and a link that a taken-over site puts into its
  directory could lead it to those of another. With a release without that file the
  worker is `gthread`, and four slow downloads keep others waiting.
- **`MALLOC_MMAP_THRESHOLD_=131072`** in `cast-tenant-*` and `cast-parent@`. Without a worker the sites scale photos in the web process, each
  with some hundred megabytes, and glibc kept them: two people who posted 30 photos with 12 megapixels each at the same time ended the site several times. With
  this setting and a cast_hosting that scales one photo at a time a site needs less than 500 MB for it (`anon` in its cgroup; the rest up to the limit is file
  cache, which Linux takes back). In shared mode, too, only the site itself ended, not its neighbours or the parent: each has a cgroup of its own. While
  two people post, their site answers visitors only after several seconds, because all four threads wait for photos; other sites do not notice.
- **Routes are replaced as a whole** (`route_swap`): written beside their place and then renamed. All routes build on `cast-tenants-busy.yml`, and when
  Traefik read it half-written, every site answered with 404 for two seconds, until Traefik read again. Traefik's log may name a directory
  `.ops-secret.…` that is gone already; it reads again at once.
- **Traefik packs only text.** Packed audio has no length and no byte ranges.
- **The unit names the release** by its commit. An update therefore moves site by
  site, and a failed one does not affect the others. The failed one may already have the
  new unit or a migrated database; it stays listed as stale until an update of it
  succeeds, also when the deploy goes back to the release before.

## Configuration (`CastTenantsConfig`)

| Field | Default | Notes |
|---|---|---|
| `source`, `tool` | required | checkouts of cast_hosting and of ops-deploy with their commits; use `core.git_source.fetch_source`, because everything in the directory is published to the host under that commit |
| `domain` | required | parent of all sites; a wildcard record has to point to the host |
| `agent_url` | required | origin of the management site, `https` (or `http` on the host itself); with `https` the CMS of every site links to its `/dashboard/` |
| `cert_resolver` | `letsencrypt` | name in Traefik's static configuration |
| `port_base`, `max_tenants` | `20000`, `200` | loopback ports of the sites; the two ports below them are those of `cast-tenants-busy.socket` and, one lower, `cast-tenants-packages.socket`. After a change neither may be the port of an existing site: the socket would not start and the deploy fail |
| `threads`, `memory_max` | `4`, `768M` | per site |
| `shared_max_awake`, `shared_idle` | `60`, `120` | sites in shared mode: how many run at once, seconds until one sleeps |
| `status` | none | `StatusEndpointConfig`: `port`, metrics-httpd release, optionally `bind`, `path`, `auth_user` |
| `voxhelm` | none | `VoxhelmConfig`: `api_base` (an `https` origin, or `http` in the tailnet, `*.ts.net`, and on the host itself), `model` (`cohere`), `priority` (`low`), for each site `transcripts_per_day` (5) and `hours_per_day` (8), for the host `transcripts_per_day_all_sites` (20); see [Transcripts](#transcripts) |
| `mediahelm` | none | `MediahelmAccess`: `api_base` (an `https` origin) and `group`, the name in Mediahelm's `site_groups`; see [Photos and videos](#photos-and-videos) |

Secrets: `agent_token` and `login_public_key` (32 raw bytes in base64), with `status`
also `endpoint_password`. Optional is `voxhelm_token` (`optional_secret_keys`): when it is missing or empty, `voxhelm` has no effect, and a deploy
takes the access away from the sites again. The same holds for `mediahelm_site_secret` and `mediahelm`; it is Mediahelm's `site_secret_<group>`.

The host needs `uv` in `/usr/local/bin`, Traefik with a file provider on
`/etc/traefik/dynamic`, and Python 3 for pyinfra. ffmpeg is installed.

## Going back

Deploy with the previous commits, best while no order runs: an older agent does not know the
orders in `/var/lib/cast-tenants-agent`, and a newer one that comes later asks the management site before it
goes on with them. The deploy finds their directories complete and
updates the sites to them. Migrations are not undone. A tool from before the agent had
two workers does not know the locks of a site and of the imports: before going back to
one, let an import that was started by hand come to its end.

**A cast_hosting without private sites** (no `hosting/private_site.py`) would show every private site to everybody. As long as there is one, a deploy
of such a version stops before its first change and names the sites; so does a dry run. While a restore has not come to its end, `restored`
counts: `private` always, `unknown` if the site has a database. A database that does not answer counts, too. Suspended ones count, because `resume` would open them. Keep the newer cast_hosting, or let the owners open their sites. Should somebody make a site
private during the deploy, `cast-tenants update` leaves that site on its release and fails for it. A tool from before this check does not
look: go back with cast_hosting first, then with the tool.

A tool from before `restored` cannot read the record of a site whose restore did not come to its end, and then works for no site any more. That is on
purpose: it would let in everybody of the backup. `grep -l restored /etc/cast-tenants/tenants/*.json` finds them; run `cast-tenants update` first.

A tool from before `cast-tenants publish` leaves `cast-tenants-publish.timer` running, whose command it does not
know: the service fails every minute without harm. Stop and disable the timer until the newer tool is back; episodes with a
date wait until then. Such a tool also refuses to read the record of a site whose mail address it does not know
(`&` or umlauts), and then works for no site any more. Look at them before with
`grep email /etc/cast-tenants/tenants/*.json`. With one of them keep the present tool and go back only with cast_hosting.

A tool from before `cast-tenants transcripts` does the same with `cast-tenants-transcripts.timer`: stop and disable it. The sites lose the button with the
update by that tool, and open orders wait until the newer one is back. `/etc/cast-tenants/voxhelm-token` stays; delete it when
the key is not needed any more. A cast_hosting from before `run_transcripts` needs nothing by hand: its sites get no access to Voxhelm.

**Without Mediahelm again.** Take `mediahelm` out of the configuration and deploy: the sites lose their keys with the update and scale photos themselves, and what was open waits. Converted photos and
videos stay. A cast_hosting from before `run_conversions` does the same by itself, also with the present tool. Photos that were waiting at that moment stay without their sizes, and visitors
see the original; `manage.py sync_renditions` of the site makes them. No database has to be changed for that. A tool from before `cast-tenants conversions` leaves three things behind:

- `cast-tenants-conversions.timer` runs on with a command it does not know: stop and disable it.
- `/etc/cast-tenants/mediahelm-site-secret` stays: delete it.
- Its transcripts take open orders for photos for their own, start a run for them every minute and report the site as late. So take `mediahelm` out first and, for a site where orders are
  open, execute `DELETE FROM django_tasks_database_dbtaskresult WHERE backend_name = 'cast_conversions'` in its database, as its account.

A tool from before `cast-tenants report` leaves `cast-tenants-report.timer` running, whose command it does not know: stop and disable it. It takes the numbers out of the
environments with its update, so that the sites take every login link for their address again, and does not compare them in orders. The newer tool asks for them again;
the management site answers with the same ones.

A tool from before `cast-tenants start` leaves `cast-tenants-start.service` enabled and its command unknown: the
service fails at boot, and `cast-tenants.target` starts all sites at once, as before.

A tool from before `suspend` cannot read the record of a suspended site and then works for no site any more. That is on
purpose: it would open the site. While a site is suspended, keep the present tool and go back only with cast_hosting, or resume
the site first. `grep -l suspended /etc/cast-tenants/tenants/*.json` finds them.

A tool from before `export` cannot read the record of a site with another time zone than `Europe/Berlin`, and then works for no
site any more. Only `import-package` makes such records; `grep -l time_zone /etc/cast-tenants/tenants/*.json` finds them. With one of
them keep the present tool and go back only with cast_hosting. Such a tool refuses the order `export`. It leaves
`cast-tenants-packages.socket` and the rules for old files in place, both harmless, but its routes no longer lead there.
A tool from before `importing` cannot read the record of an import that did not come to its end, and then works for no site any
more. That is on purpose: it would open the site. `grep -l importing /etc/cast-tenants/tenants/*.json` finds them; let a running
import end and `remove` the others first.

A tool from before `check_copy` cannot read the record of a copy to look at, and then works for no site any more. That is on purpose: it
would publish what is due there. `grep -l check_copy /etc/cast-tenants/tenants/*.json` finds them; `remove` them first.
The same goes for a site whose restore with `"replace": true` was stopped hard (`grep -l replacing`): run `cast-tenants update` first.

A cast_hosting from before `export_site` gives a site that has only a blog an empty podcast at `/show/` with the next update, and
its start page leads there.

A cast_hosting from before 82f3a53 works with the databases that 82f3a53 has migrated, and imprint and privacy policy lose their
text on the pages until the newer one is back. It keeps the pictures of galleries in another table, which is copied only once: **a
gallery made or changed while the older one runs answers 404 for its pictures after the way forward**, until somebody publishes
that page again.

Before going back to a tool without shared mode, or to a cast_hosting without
`hosting/shared.py`, move every site to a service of its own (`cast-tenants mode <slug> own`):
such a tool cannot read the record of a site in shared mode. Deploy the old tool from its own
checkout, as with every pin: the controller writes the settings that its tool knows.
