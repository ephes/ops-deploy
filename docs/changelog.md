# Changelog

## Unreleased

- [zulip](services/zulip.md): new. Zulip runs natively under a user of its own, beside the PostgreSQL, Redis and nginx of the host, with Gunicorn instead of uWSGI,
  PGroonga for the search and attachments in S3. `zulip-release` on the host does updates, the way back, restores and invitations without mail. There is a backup runner
  for Echoport, `zulip_backup.py.j2`. An nftables table of its own keeps the other users of the host away from Zulip's ports, because Zulip trusts loopback. Needs
  PostgreSQL 14 or newer on the host.
- [cast_tenants](services/cast_tenants.md#photos-and-videos): a Mediahelm makes the sizes of the photos and converts the videos of the sites, instead of their web processes. New:
  `mediahelm` (`MediahelmAccess`) with address and group, and the optional secret `mediahelm_site_secret`; without them nothing changes for the sites. The key of a site
  follows from its number, so it needs no deploy; a site without a number gets none. `cast-tenants-conversions.timer` looks three times a minute and starts a run with its own memory limit
  for each site that needs one, `cast-conversions-<slug>`; there is no process for sites at rest. The originals leave the host: tell the customers. A restore throws away the orders in the database of the
  copy. The status report has the new `$.conversions.late`: add it to the monitoring after the deploy, because older reports do not have it. Needs a cast_hosting
  with `run_conversions`. Before going back to an older commit see [Going back](services/cast_tenants.md#going-back).
- [cast_tenants](services/cast_tenants.md#decisions): posting 30 photos with 12 megapixels no longer ends a site at its `memory_max`. The services of
  the sites and the parents of sites in shared mode run with `MALLOC_MMAP_THRESHOLD_=131072`, so that the memory for a photo goes back
  to Linux after it. Needs a cast_hosting with django-cast d2da579f or later, which scales one photo at a time; each alone is not enough. No new setting and the
  same limit. The deploy restarts every site once; those in shared mode wait meanwhile for their parent, which restarts too.
- [mediahelm](services/mediahelm.md) and [mediahelm_worker](services/mediahelm_worker.md): new. An intake takes images and videos from
  websites, and Macs convert them. The intake listens on one address in the VPN; Traefik only knows the API of the websites, so
  `/worker/` cannot be reached through it. A worker runs as a LaunchDaemon or, if Apple's encoder needs a logged-in user, as a
  LaunchAgent; the deploy fails if the worker cannot convert videos there.
- [mediahelm](services/mediahelm.md#groups-of-sites): groups of sites whose keys follow from one secret (`site_groups`, secret
  `site_secret_<group>`), so a new site needs no deploy. All sites of a group share `group_max_bytes`, and `blocked_sites` shuts out single
  ones. With a group `mediahelm.env` holds a secret and not only hashes. Without the new settings nothing changes. Needs a Mediahelm that
  knows `MEDIAHELM_SITE_SECRETS`; an older one ignores all three.
- [django_site](services/django_site.md#static-files-and-the-running-site): going back to an older version of a theme no longer
  breaks its pages. `collectstatic` left out files whose copy was newer than the source, so the `manifest.json` of the
  newer version stayed and pages answered with 500 (`Missing staticfiles manifest entry`), until a later deploy copied it. The
  deploy now makes `collectstatic` copy every file again. Holds for all sites without `--clear` in `steps.collectstatic_args`. No new
  setting, and nothing to do: it takes effect with the next deploy that changes the code or the dependencies.
- [django_site](services/django_site.md#restore-scrub): **Changed:** `<unit>-restore-scrub.service` runs `manage.py migrate` after the
  scrub. When the host has newer code than the environment its database is copied from, tables and columns were missing after
  the restore and pages answered with 500. A failed migration counts like a failed scrub: the restore returns to the old database,
  and the site does not start on a half-migrated one. The unit may now write where the hardened web unit may, and each of its two commands has 5 minutes; before,
  it had no limit. `<unit>-restore-switch-back.service` first stops a migration that still runs. Only for sites with `restore_scrub`;
  deploy them once, the runners stay as they are. No new setting.
- [cast_tenants](services/cast_tenants.md#suspended-sites): below `/cms/` of a suspended site the notice now says that the plan is over, that
  nothing has been deleted and how to keep what was just written, with a link to the customer's account. Visitors read the same as before,
  now with a readable layout. The status stays 503. No new setting, and no route changes.
- [cast_tenants](services/cast_tenants.md#the-number-of-a-site): every site has a number that never changes (`site_id`). After a removal and a restore the same name could
  mean two sites, and orders and login links for one were taken by the other when the mail address was the same. The number comes with the order, is in the environment of the site and
  in its backup, and is compared in orders, restores and login links. The new `cast-tenants-report.timer` tells the management site every five minutes which sites there
  are. Existing sites get their numbers by themselves, with the restart of the next deploy when the management site has `PUT /agent/sites` by then, otherwise later. Needs a cast_hosting that knows
  `PDCST_SITE_ID` for the login links. No new setting. Before going back see [Going back](services/cast_tenants.md#going-back).
- [cast_tenants](services/cast_tenants.md#suspended-sites): the new report also says which sites are suspended. A restore can bring back a suspension that is long over, or a site without the one it
  has now; the management site then sends the order again.
- [cast_tenants](services/cast_tenants.md#the-number-of-a-site): the new report also has the published feeds of each site, so that the management site can show their real addresses.
  Needs a cast_hosting with `feed_addresses`; without it the report has none.
- [cast_tenants](services/cast_tenants.md#who-was-let-in-at-the-time-of-the-backup): a restore lets nobody back in who was shut out after the backup. Before, a site that
  was made private since came back public, and removed guests and revoked accesses of programs worked again. The site now stays closed until
  cast_hosting's `close_restored_site` has run, also after a restore that broke off, a restart of the host or an update. **Changed:** after every restore everybody signs in
  to the CMS again and every program needs a new access. When the present state of a site is lost, a copy with the tables for private sites comes back private; its owner opens
  it in the CMS.
- [cast_tenants](services/cast_tenants.md#who-was-let-in-at-the-time-of-the-backup): after a restore an editor who was removed since the backup could sign in again. **Changed:** every
  restore now switches off all accounts of the CMS but the owner's before the site answers, also for a copy to look at and after the loss of a host. The owner switches them on again
  under Settings > Users. Needs a cast_hosting with `switch_off_restored_accounts`; with an older one `"replace": true` is refused and a lost site stays closed until the next deploy.
- [cast_tenants](services/cast_tenants.md#after-the-loss-of-a-host): after the loss of a host the operator can open the podcasts for the public, several at once, with
  `cast-tenants open-restored <slug> …`; without a name it lists them. A site that was private in its backup, or once before, stays closed, and so does one in
  whose CMS somebody has signed in since. Every restore now says what the site was in the backup and when that was made. No new setting.
- [cast_tenants](services/cast_tenants.md#decisions): a deploy no longer lets all sites answer with 404 for up to two seconds. Traefik could read `cast-tenants-busy.yml`, or the
  route of a site, while it was being written. These files are now replaced as a whole (`route_swap`). No new setting.
- [cast_tenants](services/cast_tenants.md#status-for-the-monitoring): the monitoring no longer reports a private site as down and expects no public feed of it. For public
  sites it is as strict as before.
- [cast_tenants](services/cast_tenants.md#going-back): a deploy of a cast_hosting that does not know private sites stops before its first change as long as there is one, and names them.
- [cast_tenants](services/cast_tenants.md#transcripts): transcripts by Voxhelm at the click of a button. New: `voxhelm` (`VoxhelmConfig`) with address,
  model, priority and limits, and the optional secret `voxhelm_token`; without it nothing changes for the sites. `cast-tenants-transcripts.timer` looks for orders
  every minute and gives each site a run of its own, which updates and orders wait for. Suspended sites, copies to look at and sites during an import
  start nothing. `cast-tenants activate` now restarts the site, which gets its access then. The status report has the new
  `$.transcripts.late`: add it to the monitoring after the deploy, because older reports do not have it. Needs a cast_hosting with `run_transcripts` (46bc4b5).
  Before going back to an older commit see [Going back](services/cast_tenants.md#going-back).
- [vaultwarden](services/echoport_runner.md#putting-a-restored-database-in-place-_restore_switchpyj2): the backup includes the settings
  saved in the admin panel (`data/config.json`). Before, a restore reported success, but settings saved after the backup stayed in
  force, so the admin panel and registration could stand open. On an empty host the settings were gone. A restore now moves the
  host's file aside, also when the archive has none (all archives until now), and warns if the restored settings open the admin panel or
  registration. Holds for the Echoport runner (register `vaultwarden-backup` again) and for `files/backup.sh` and
  `files/restore.sh`. No new setting.
- [vaultwarden](services/vaultwarden.md#what-the-deploy-does): the deploy recognizes the disabled admin panel of Vaultwarden 1.38.0, which answers with
  404 instead of 200. Before, every deploy restarted Vaultwarden and ended with "admin panel did not return the disabled page".
- [cast_tenants](services/cast_tenants.md#backup-and-restore): the backup of the podcast sites notices a damaged stored file. Before, it
  recognized one by name and size only and reported success, while no backup that names the file could be restored. Every
  stored file is now read once a week, spread over the runs, and a damaged one is replaced from the host. If the host no longer has
  it, the run stores its backup and fails with the site and the affected backups. Register `cast-tenants-backup` again. No new setting.
- [cast_tenants](services/cast_tenants.md#backup-and-restore): the copy of a site that was uploaded for a restore which never began no
  longer stays on the host for good. systemd-tmpfiles removes it after a day. No new setting.
- [cast_tenants](services/cast_tenants.md#two-parts): after a deploy that stopped between the files of the agent and its restart, the
  next one restarts it. Before, it found all files as they should be, and the agent went on with the old tool and token. No new setting.
- [cast_tenants](services/cast_tenants.md#backup-and-restore): a backup during a restore with `"replace": true` no longer has the
  database of one state and the files of the other. The snapshot notices the exchange and copies that site again.
- [cast_tenants](services/cast_tenants.md#backup-and-restore): a restore with `"replace": true` that breaks off leaves a whole
  site. Before, the directory of the site could stay empty or half full, and the next update set up an empty podcast there. The copy
  is now prepared beside the site and takes its place at once; when that fails, the former files come back and the site
  starts again, after a hard stop with the next update. No new setting.
- [cast_tenants](services/cast_tenants.md#a-copy-to-look-at): a site that a restore sets up under another name publishes nothing by
  itself any more. Before, the timer went by the dates of the backup and put episodes online that were called off in the
  original since. Such a copy can also be removed when the original was suspended. `cast-tenants activate <slug>` makes it an
  ordinary test site. Copies from before this change are not marked: remove them before the deploy. Before pinning an older commit,
  remove the copies ([Going back](services/cast_tenants.md#going-back)). No new setting.
- [cast_tenants](services/cast_tenants.md#a-whole-site-as-one-file): when the result of an `export` got lost and the order came
  again, the owner no longer read that files are missing in the package. The host keeps the notes beside it and repeats them.
- [cast_tenants](services/cast_tenants.md#backup-and-restore): a file that an editor deletes while the backup copies the site no
  longer makes the copy incomplete. Before, the copied database could name a picture that the backup did not have, and the run
  reported success. The snapshot now compares both and copies such a site again. The status report has the new
  `$.backup.incomplete`: a site has lost a file that its database still names. Add it to the monitoring after the deploy,
  because older reports do not have it. The backup runner stays as it is. No new setting.
- [cast_tenants](services/cast_tenants.md#a-whole-site-as-one-file): `import-package` opens the new site only when the package is
  in. Before, service and address came first, and while the import ran, and after a hard stop for good, everybody who knew the
  address of a file could load audio and pictures of drafts. An import that did not come to its end stays closed through restarts,
  updates and orders; the same command begins it again, `remove` takes it away. No new setting. Before pinning an older commit,
  remove unfinished imports ([Going back](services/cast_tenants.md#going-back)).
- [echoport_runner](services/echoport_runner.md): every step that a runner starts gets a result. The Daybook operations bridge
  never reported `backup` and `upload` as done, and the note on removed old work directories left `init` open in runners
  that do not report on it again (podcast sites, uploaded files). Such a note about directories that could not be removed
  is now a `WARNING`. Register the runners again.
- [echoport_runner](services/echoport_runner.md#uploaded-files-of-another-host-remote_files_backuppyj2): the backup of uploaded
  files notices a damaged stored file. Before, it recognized one by name and size only and reported success, while no backup
  that names the file could be restored. Each run now reads a seventh of the stored files and replaces a damaged one from
  the host. If the host no longer has it, the run stores its backup and fails with the names of the affected backups.
  Register the runners again. No new setting.
- [paperless](services/paperless.md#deployment-and-recovery): a restore no longer replaces the installed units. An archive
  from before 2026-12-29 has units without `RequiresMountsFor`; after its restore Paperless would have started without the
  data disk at the next boot. Holds for the Echoport runner (register it again) and for `files/restore.sh`.
- [echoport_runner](services/echoport_runner.md#directory-trees-in-an-archive-_file_treespyj2): a restore and its rollback
  compare files by content. Before, a damaged file with the size and time of the restored one stayed, and the restore
  reported success. Runners with whole directories: FastDeploy, Weeknotes, Paperless, SnappyMail, Vaultwarden, Home
  Assistant, Minecraft Java, Graphyard, Delve and UniFi. Takes effect when they are registered again. The restore commands
  outside Echoport (FastDeploy, Paperless, SnappyMail, Tailscale, UniFi, Vaultwarden, work_app) do the same with the new
  pin. Such restores read both sides once and take longer with many gigabytes; backups do not.
  Media of marina and Villa Kunterbunt sites are still compared by size and time, because the guard of the backup key does
  not know the option; the linked section has the way around it.
- [cast_tenants](services/cast_tenants.md#two-parts): the start page of the CMS of every site links back to the customer's account
  on the management site (`ACCOUNT_URL`, derived from `agent_url`). Existing sites get the link with the next deploy. Needs a
  cast_hosting that knows `ACCOUNT_URL`; an older one ignores it. No new setting.
- [cast_tenants](services/cast_tenants.md#a-whole-site-as-one-file): new order `export`. The agent writes a whole site, open or
  suspended, into one file; its owner downloads it from the site's own address for seven days, with a link that the
  management site signs. By hand: `cast-tenants export` and `cast-tenants import-package`, which sets up a new site from such a file. Needs a
  cast_hosting with `export_site`. The deploy adds `cast-tenants-packages.socket` on the port two below `port_base` (19998): it must
  be free. No new setting. Before pinning an older commit, look for sites with another time zone ([Going back](services/cast_tenants.md#going-back)).
- [cast_tenants](services/cast_tenants.md#status-for-the-monitoring): `$.feeds.broken` no longer reports a site that has only a blog, or
  whose podcast is not at `/show/`. All podcasts of a site are checked.
- [cast_tenants](services/cast_tenants.md#backup-and-restore): an import that loads an audio file, or an upload in the CMS, no longer
  fails the backup of all sites ("A file of … changed while it was copied"). The snapshot leaves out unfinished files, and
  `tmp/` in a site's directory is the place for them from now on. Existing backups stay as they are.
- [cast_tenants](services/cast_tenants.md#status-for-the-monitoring): **changed limit.** `$.backup.old` reports a site after three
  hours without a good copy instead of 36, for a backup that runs every hour. With a daily backup it reports all
  sites for most of the day. So first make a backup, then deploy `cast_tenants` with this commit and switch the backup to every
  hour, all within three hours. Going back: first `cast_tenants` with the commit before, then the daily backup.
- [cast_tenants](services/cast_tenants.md#suspended-sites): new orders `suspend` and `resume`. A suspended site is closed to
  visitors, feed, audio and CMS included: every address shows a short notice with status 503, so podcast apps keep the
  subscription. Nothing is deleted, the backup goes on, and the site stays closed through restarts, updates and restores until
  `resume` brings it back. Updates migrate its database at once. The status report has `$.sites.suspended`. Nothing changes for
  the other sites. Before pinning an older commit, resume suspended sites: an older tool cannot read their records.
- Rebuilding a host, second drill. Nothing changes on a host that is set up:
    - [echoport_runner](services/echoport_runner.md#putting-a-restored-database-in-place-_restore_switchpyj2): a
      restored SQLite database keeps the mode of the one it replaces (`0600` where there was none). Before, it was
      readable for every account, and deploys that write to Nyxmon's database refused it. Takes effect when the
      runners are registered again.
    - [postgres_install](infra.md#postgres_install): replaces the `pgdg.sources` of `postgresql-common`'s script. With
      both files every `apt` call failed.
    - [homeassistant](services/homeassistant.md#first-deploy-on-an-empty-machine): the first deploy on an empty machine
      ends right after the installation and says what to do next. Before, it failed after three minutes with
      "failed during readiness" and could get the machine's own address banned.
    - [postfixadmin](services/postfixadmin.md): removes nginx's default site, as SnappyMail does
      (`disable_default_nginx_site`). Before pinning an older commit, take the setting out of a PostfixAdmin config.
    - [snappymail](services/snappymail.md): the first deploy no longer fails its final check when `remove_domains`
      names the host, whose domain file SnappyMail creates at the first request.
    - [mail_spam](services/mail_spam.md): the first deploy after a restored configuration no longer stops in
      systemd's start limit for rspamd.
    - [mail_backend](services/mail_backend.md): compiles a Sieve script again when the compiled one is not newer, as
      after a restore. Dovecot logged an error for each delivered mail.
- [encrypted_volume](infra.md#boot-without-the-volume): **changed defaults.** A host starts without the volume's disk:
  `mount_opts` and `crypttab_options` now have `nofail`, and `/etc/crypttab` names the disk by its LUKS UUID instead of
  `device`. Before, a missing disk sent the boot to systemd's maintenance prompt (no SSH), and only a side effect of
  Ubuntu's GRUB package could bring it back out. The next deploy rewrites both lines and remounts in place once; they
  take effect at the next boot. First deploy the services that write to the volume (next entry).
- [mail_backend](services/mail_backend.md#dovecot-and-the-mailboxes-filesystem),
  [mail_monitoring](services/mail_monitoring.md) and [paperless](services/paperless.md#deployment-and-recovery): Dovecot,
  the mailbox cleanup and the four Paperless units no longer start without the filesystem with their data
  (`RequiresMountsFor`). Paperless restarts once with the next deploy, Dovecot does not. The scanner's bind mount is
  optional at boot, too, and the directory under it belongs to root, so that no scan is left unseen on the system disk.
- [traefik](traefik.md#ordinary-deployment-on-enrolled-hosts): the ordinary deployment of an enrolled host no longer
  fails its isolated proof because an application redirects or answers 404 itself. The proof compares every probe with
  the installed Traefik in the same isolation, and refuses more than before: a candidate that answers any probe
  differently. The report names `stable`, `ingress_preserved` and the deviating probes; the deploy's error says which
  pair failed, why and where the report is. Nothing to configure.
- [traefik](traefik.md): when ssh itself fails, the transaction and probe commands say so and point to
  `~/.ssh/known_hosts`. Before, a changed host key read only "inspect: failed (exit 255)".
- [echoport](services/echoport.md#other-s3-stores): new `MinioAccount(provision=False)` for a store whose own deploy
  creates the account on another host. Echoport then deploys without a RustFS on its host. The default is unchanged.
  Before pinning an older commit, take the setting out of the config.
- [echoport_runner](services/echoport_runner.md#fastdeploy-restore-recovery): FastDeploy restores on a machine that has
  no runner directory yet, and ends the runs the archive holds as open. Before, the restore refused there ("Missing
  safety snapshot directory: deploy_runners"), and after every restore FastDeploy's deploy refused because of an "open
  deployment". Takes effect when `fastdeploy-backup` is registered again. The archive format stays the same.
- [backup](infra.md#declared-zfs-storage-and-scheduled-backup-configuration): the mail pull copies nothing and fails when the source holds less
  than 80 % of the mail files or of the database dump that the copy has. Before, a rebuilt mail host without its data
  would have emptied the copy. No new setting. The next deploy replaces the script.
- [echoport_runner](services/echoport_runner.md#directory-trees-in-an-archive-_file_treespyj2): FastDeploy, Weeknotes,
  Paperless, SnappyMail and Vaultwarden. A link out of a backed-up directory no longer makes the whole archive
  unusable: backup and restore name it in a warning, the restore leaves it out. Older archives are restorable, too. A
  file that the running service deletes during the copy no longer fails the backup; the copy is repeated until it is
  complete. Takes effect when the runners are registered again, as do the next four entries.
- [echoport_runner](services/echoport_runner.md#directory-trees-in-an-archive-_file_treespyj2): the same for Home
  Assistant, Minecraft Java, Graphyard, Delve and UniFi. Home Assistant refuses an archive without `config` or `data`
  before it stops anything.
- [echoport_runner](services/echoport_runner.md#a-run-that-is-ended-with-sigterm-_terminationpyj2): a runner that
  receives SIGTERM starts the services it stopped, after a rollback where it had changed something. An output that
  FastDeploy closed at its time limit no longer ends a runner halfway. Applies to all runners that stop a service,
  except Delve (own rule), Heis and Villa Kunterbunt.
- [echoport_runner](services/echoport_runner.md#putting-a-restored-postgresql-database-in-place-_postgres_switchpyj2):
  the same runners and PostfixAdmin. A rollback removes files that only the restore created. After a failure or Ctrl-C
  before the first change the services start again, and the result names one that does not. A restored FastDeploy or
  Weeknotes unit file is loaded.
- [echoport_runner](services/echoport_runner.md#putting-a-restored-postgresql-database-in-place-_postgres_switchpyj2):
  Paperless keeps unread documents in `consume`, and its safety snapshot holds every directory the archive replaces.
  PostfixAdmin restores `active` of domain assignments and names admins the archive lacks. A SnappyMail backup fails
  without its PHP pool file.
- [echoport_runner](services/echoport_runner.md#how-long-a-marina-backup-or-restore-stops-the-site): runners on
  `marina_staging_backup.py.j2` start the site again right after the copy, not after the upload. A lost connection
  or a store that hangs no longer leaves the site stopped: the restart is armed before the stop and tried again, and
  every command has a time limit.
- [echoport_runner](services/echoport_runner.md#putting-a-restored-database-in-place-_restore_switchpyj2): a failed
  Home Assistant restore also puts the Thread network (and a separate Matter directory) back. It reported "Rollback
  completed" before, with the archive's network in place.
- [echoport_runner](services/echoport_runner.md#dumps-between-the-hosts-_remote_dumppyj2): the homepage and
  python-podcast runners no longer write a dump to `/tmp` of the source host. The one a restore uploads to staging is
  readable by postgres only. If it cannot be removed, the run says so and the next one removes it. The step
  `copy_dump` is gone. All three changes take effect when the runners are registered again; no guard change.
- [paperless](services/paperless.md#python-packages): the Python environment now holds exactly the versions of the
  release's `uv.lock`, plus gunicorn at a pinned version; packages outside the lock are removed. The next deploy
  installs the packages once, with Paperless offline during it and one rebuild of the search index. The environment
  before the change stays in `.venv.previous` for the way back. No migration, no new setting. The file
  `.python-security-constraints.txt` in the site is no longer used.
- [gotosocial](services/gotosocial.md): release 0.22.3 -> 0.22.6 (0.22.4 was never published, 0.22.5 withdrawn). It
  closes a hole through which a remote account could change another remote account's posts, and no longer advertises
  OAuth code challenges, which it never supported. No migration, no new setting. The next deploy restarts the
  service once.
- [mastodon](services/mastodon.md#build-migration-and-rollout): new `nginx_robots_disallowed_agents` adds crawlers to
  Mastodon's `/robots.txt`, and with `nginx_access_log_timing` each line ends in the client's address
  (`client="..."`). Where either is set, the next deploy restarts mastodon-nginx once. Before pinning an older commit,
  take the new setting out of the config.
- [traefik](traefik.md#deploy_traefik): new `access_log_user_agent` (off by default) writes the `User-Agent` to the
  access log. Traefik restarts once when it is switched. Before pinning an older commit, take it out of the config.
- [private_paths](base.md#private_paths): new `owner_only_paths` closes a directory and every file in it to the group
  as well (0700, 0600).
- [echoport_runner](services/echoport_runner.md#uploaded-files-of-another-host-remote_files_backuppyj2): new runner
  template `remote_files_backup.py.j2` for uploaded files on another host. It stores each file once, and a restore
  puts a checked copy into a new directory on the Echoport host.
- [delve](services/delve.md#echoport-restore): backup and restore include the images attached to feedback. Takes effect
  when the runner is registered again.
- Databases and documents are no longer readable for every account on the host. The next deploy changes modes only
  and restarts nothing because of them:
    - [homelab](services/homelab.md): the database is 0600 and the home 0750, after a restore too.
    - [archive](services/archive.md), [homeassistant](services/homeassistant.md): the home is 0750.
    - [echoport](services/echoport.md#what-the-deploy-does): the site is 0750; the home and the logs stay open.
    - [paperless](services/paperless.md#deployment-and-recovery): `external_storage_root` and the
      scanner's SFTP chroot are 0750.
    - [django_site](services/django_site.md#configuration-djangositeconfig): new `private_home` (off by default)
      for the home, the site and its cache.

  An account that reads there under its own name (a web server, a log shipper) needs the service's group or an ACL
  first. Deploying an older commit opens them again.
- [private_paths](base.md#private_paths): new base deploy that closes leftovers of removed services to other users.
- Tests: the Traefik transaction tests no longer fail at random with several workers ("cached stub ... was changed in
  place"). One helper rewrote stubs that all workers share. Any such write now fails the next use of the stub, in a
  serial run too.
- Tests: the suite waits and computes less, and tests of timeouts and kills no longer depend on the machine's load
  ([Development](development.md)). No change to a deploy.
- [work_app](services/work_app.md#journal): the journal no longer gets a line for every successful `GET` request. The
  next deploy restarts the app once.
- [logyard](services/logyard.md) (Vector): cancelled queries of Loki are no longer shipped as warnings and errors.
- [traefik](traefik.md#deploy_traefik): new `https_read_timeout_seconds` for uploads that take longer than Traefik's
  60 s. Without it the static configuration stays byte for byte as it was. Before pinning an older commit, take it out
  of the config; the next deploy then goes back to 60 s and restarts Traefik.
- [timer_schedules](base.md#timer_schedules): new base deploy that gives packaged timers a fixed time.
- [cast_tenants](services/cast_tenants.md): a worker of the agent that has no order asks every ten seconds instead of
  every five.
- [external_bind_storage](base.md#external_bind_storage): unit files are 0644 instead of 0600; systemd warned about each
  of them at every load.
- graphyard and mailgun_relay: the HTTPS redirect of each route file has its own name. Both files defined
  `redirect-to-https`, and Traefik used only one of the two.
- [echoport](services/echoport.md#what-the-deploy-does): new daily `echoport-token-check.timer`. Its run fails when
  a FastDeploy service token that Echoport uses expires within `token_warn_days` (21) or is
  unusable, so that [timer_watch](services/timer_watch.md) reports it before backups fail. It renews nothing.
  Before pinning an older commit, stop and disable the timer, remove its two units and take it out of your
  `timer_watch` list.
- [software_estate_publisher](services/software_estate_publisher.md#failed-deliveries): a certificate that does not
  verify (a captive portal) no longer blocks a report until somebody retries it by hand; it is sent again after an
  hour. The programs changed, so the next deploy installs a new release directory. A report that an older release
  already blocked needs one run with `--send-only --retry-blocked`.
- [voxhelm](services/voxhelm.md): a run of the artifact pruning ends after 30 minutes, the monthly token rotation of
  the `heis_production_backup` runner after 10. A hanging run blocked every later one.
- [static_site](services/static_site.md): new `traefik_noindex` (off by default) adds
  `X-Robots-Tag: noindex, nofollow, noarchive` to the site's HTTPS answers. Without it every route stays
  byte for byte as it was. Before pinning an older commit, take `traefik_noindex` out of the config; the next
  deploy then removes the header.
- [agent_run_vibe](services/agent_run_vibe.md): `claude-code` also works in private repositories
  listed in the new `private_repos` (default none): the caller sends the code as a git bundle after
  the job (`source`, at most `max_source_bytes`), the account gets no login. Jobs without `source` work
  as before. Before pinning an older commit, take both settings out of the config; an older starter
  refuses a job with `source`.
- [agent_run_vibe](services/agent_run_vibe.md): new profile `claude-code` for work in public
  repositories: a clone without a login, Claude's file tools and commands in its own sandbox, the
  commits back through `collect` as a git bundle. Off unless `profiles` lists it; it needs
  `repo_owners`. Before pinning an older commit, take `claude-code`, `repo_owners`, `git`,
  `code_domains` and `max_bundle_bytes` out of the config.
- [agent_run_vibe](services/agent_run_vibe.md): new profile `claude-scout` (web search and page
  fetch only, no shell, no files) and the root-only verb `token-store` for the Claude tokens. Off
  unless `profiles` lists it. Before pinning an older commit, take `claude-scout` and any `claude*`
  setting out of the config, and whenever the profile goes, delete `/var/db/agent-run-vibe/tokens`.
- [recorder](services/recorder.md#acceptance-account): the optional secrets `acceptance_email`
  and `acceptance_password` make recorderd create one activated staff account for acceptance
  runs. Without them the env file is unchanged. Wrong values stop the deploy before it builds.
  Needs a recorderd that knows the variables; an older one ignores them. Before pinning an
  older commit nothing needs to change, it ignores the two secrets.
- New service [timer_watch](services/timer_watch.md): one report per host about its own
  systemd timers (failed, overdue, running too long, not active), an authenticated
  endpoint and the Nyxmon checks. A new timer is watched without being listed.
- Our own oneshot units have a time limit, so that a hanging run ends as a failure
  instead of blocking every later one: `sanoid` 2 h (new `SanoidConfig.timeout_start_sec`), the
  Mastodon maintenance 3 h, the mail monitoring cleanup and the weekly OpenClaw restart 1 h, the
  unbound blocklist 30 min, the Nyxmon warning digest and the storage and backup collectors
  15 min, the DDNS update and the thermal, Tailscale and torrent VPN collectors 10 min.
- [fractal_monitoring](services/fractal_monitoring.md): new `BackupEndpointConfig.sanoid_datasets`
  and the summary ages `sanoid_snapshot_age_hours` and `local_snapshot_age_hours`. The times
  of timers and services in the backup report are filled in; they were always `null`. Before pinning
  an older commit, take rules on the two ages and `sanoid_datasets` out.
- [recorder](services/recorder.md#guests-from-the-internet): with `guest_basic_auth`
  guests also reach `/fonts/InterVariable.woff2` and `/api/transcription/notice`, by exact
  path, with `GET` and `HEAD` only and behind the same basic auth. The recording page loads
  both; without them it falls back to another font and cannot offer the transcription consent.
  They also reach `/api/takes/<id>/stop` (one path segment as id), with `POST` only and behind
  the same basic auth: the page's end-of-take signal, which got a 404 from outside before.
  Deploy the recorder; only its route file changes. When pinning an older commit,
  roll back your own tests for these guest paths in the same change: they fail without this rule.
- cast_tenants: the waiting page for sites that do not answer uses the shared bounded HTTP block (connection cap, header
  deadline) like the other Python endpoints; the script moved to `cast_tenants/files/busy.py`.
- [obs_daily](services/obs_daily.md#checks-that-stay-yellow): new `yellow`
  (`YellowReport`), one Telegram message for a Nyxmon check that has been yellow
  in three daily packs running, without an LLM. The pack's `nyxmon_not_ok`
  entries gain `failing` and `recovered`. Off by default. Before pinning an older
  commit, set `yellow` to `None` and take rules on `yellow.age_seconds` out, then deploy once.
- [os_apt_maintenance](services/os_apt_maintenance.md#reboot-status): the Nyxmon
  check warns about a pending reboot only after 14 days (`reboot_overdue` instead
  of `reboot_required`). Deploy every host before the checks; before pinning an
  older commit nothing needs to change, the old rule still finds its field.
- [fractal_monitoring](services/fractal_monitoring.md): a disk in standby outside
  quiet hours keeps its last SMART sample for up to 48 hours instead of turning
  unknown.
- [nfs_tls_status](services/nfs_tls_status.md): a report older than six timer
  intervals (30 minutes) is critical; three intervals stay a warning.
- [django_site](services/django_site.md#background-tasks-for-monitoring): the tasks
  endpoint reports tasks that a killed worker left behind as `abandoned`, for as long as
  they are there. They no longer count in `failed_last_6_hours`, which forgot them after
  six hours. New `TasksEndpoint.counts` adds figures from the site's own tables, one query
  each; empty by default. Before pinning an older commit, take monitoring rules on
  `abandoned` and `counts` and the setting itself out.
- [obs_daily](services/obs_daily.md#the-hand-over-point): a launchd report may name the
  installed jobs that launchd has not loaded (`missing`); the endpoint serves
  them as `launchd.missing_count` and `launchd.missing`. The new `launchd_hosts`
  keeps the reports of further Macs apart (`launchd_hosts.<host>`), with
  `behind_seconds`, the time that Mac has been awake without a report, so a
  sleeping Mac is never late. Not set by default.
- [django_site](services/django_site.md#scheduled-management-commands):
  `ManageTimer.on_calendar` also takes a tuple of schedules, and the new
  `ManageTimer.keep_success` keeps the time of a `frequent` timer's last success
  in `/var/lib/ops-deploy-timers/<unit>`, across reboots and from the first deploy on, for commands
  with hours between their runs. The defaults change nothing. Before pinning an
  older commit, take timers that use either out of the config and deploy once.
- [minecraft_java](services/minecraft_java.md#without-an-active-ufw): new
  `require_active_firewall`. `False` lets a started deploy run while UFW is
  inactive, so an update no longer needs `service_state="stopped"` and a start by
  hand; it demands the whitelist and `online_mode`. The default `True` refuses as
  before. Before pinning an older commit, take the setting out of the config.
- [django_site](services/django_site.md#scheduled-management-commands): new
  `ManageTimer.accuracy_sec` for schedules of seconds, which systemd otherwise
  runs about once a minute, and `ManageTimer.enabled`: `False` installs the units
  and keeps the timer stopped. The defaults change nothing. Before pinning an
  older commit, take every timer with `enabled=False` out of the config and deploy
  once, because an older ops-deploy would start it; then drop `accuracy_sec` and
  `enabled` from the others.
- [django_site](services/django_site.md#preloading): new `app.preload` loads a site once and forks the
  gunicorn workers from that process, so they share its memory. The open port survives a restart: visitors
  wait instead of getting a 502. Empty by default, which changes nothing.
- [minecraft_java](services/minecraft_java.md#whitelist): `whitelist_players` and
  `ops` take entries with `name` and `uuid` and refuse bare names. The server
  ignores entries without a UUID, so a whitelist of bare names let nobody in.
  Configurations without either list stay as they are.
- [django_site](services/django_site.md#background-tasks-for-monitoring): new
  `tasks_endpoint` serves figures about the db_worker's queue and the `frequent`
  timers on the tailnet: the longest wait of a due task, the longest run, recent
  failures, and the time since a timer's last success. Not set by default.
  Units of `frequent` timers now touch `/run/<unit>/last-success` after every
  successful run; the next deploy rewrites them.
- [nyxmon](services/nyxmon.md#recovery-notice): new `notify_recovery_checks`
  limits the recovery notice to the named checks. Empty by default: every check,
  as before.
- [django_site](services/django_site.md#scheduled-management-commands): new
  `ManageTimer.frequent` for commands that run every few minutes. Such a run is
  skipped while the site is down or its deploy is unfinished, does not start the
  restore scrub, and leaves no lines about successful runs in the journal. The
  default is `false` and changes nothing. Before pinning an older commit, take
  such timers out of the config and deploy once.
- New [cast_tenants](services/cast_tenants.md): podcast hosting with one
  django-cast site per customer on a shared release. An agent on the host fetches
  orders over HTTPS and sets up, fills or removes sites with pyinfra's local
  connector; an operator can hand the same command an order by hand. The agent works
  on two orders at a time and imports run one after the other, so a long import does
  not hold up a new site.
- [cast_tenants](services/cast_tenants.md#episodes-with-a-date): episodes with a date go online on all sites, new
  ones included. New command `cast-tenants publish`, started every minute by the new
  `cast-tenants-publish.timer`; the status report has `$.schedule.late`. Orders take every mail address that
  Django takes except quoted names, IP addresses and `localhost`: `info@bäckerei.de` and `a&b@example.org` were
  refused. A restored site no longer counts against `new_names_per_week` under its own name. Before pinning
  an older commit for long, stop and disable the timer.
- [cast_tenants](services/cast_tenants.md): after a restart the agent goes on with its orders at
  once instead of after 15 minutes. Slow downloads no longer keep the threads of a site (needs a
  cast_hosting with `gunicorn.conf.py`; the unit names no worker class any more), and Traefik no longer
  packs audio, which lost its length and byte ranges.
- [cast_tenants](services/cast_tenants.md#many-sites-at-once): after a boot the sites start a few at a time
  instead of all at once, and a site that does not answer shows a page with 503 and `Retry-After` instead of a
  502. An answer that takes longer than two minutes ends the same way. New command `cast-tenants start`,
  new units `cast-tenants-start.service`, `cast-tenants.target` and `cast-tenants-busy.socket`. The port below
  `port_base` is used now (19999 by default), so the smallest `port_base` is 1025. A site can no longer open
  another port than its own. `shared_max_awake` is 60 by default, not 20: sites with listeners keep their place.
- [cast_tenants](services/cast_tenants.md): the service of a site starts gunicorn with
  `--forwarder-headers=` like the other gunicorn units, a
  [second layer](traefik.md#second-layer-gunicorn-ignores-forwarder-headers) behind Traefik, which
  already deletes these headers. Sites in shared mode get the same from a cast_hosting whose
  `sharedparent/server.py` sets `forwarder_headers`. The next deploy restarts the sites once.
- [cast_tenants](services/cast_tenants.md#shared-mode): a site can run as a copy of one
  parent process per release instead of a service of its own, switchable per site with
  `cast-tenants mode <slug> shared|own`; new fields `shared_max_awake` and `shared_idle`.
  Existing and new sites keep a service of their own. The deploy sets
  `net.ipv4.tcp_migrate_req=1`. Before pinning an older commit, move all sites back.
- [cast_tenants](services/cast_tenants.md#backup-and-restore): backup of all sites
  with the new runner template `cast_tenants_backup.py.j2` (new customers are in it
  without a change, media files are stored once), restore of a single site under a
  new or its own name, and a [status report](services/cast_tenants.md#status-for-the-monitoring)
  that names dead sites, broken feeds, stuck orders and old backups in one entry each.
- [Traefik transactions](traefik.md#acme-key-type): new action `acme_key_type`
  moves a transaction-managed host from RSA to ECDSA P-256 certificates. It
  renews a copy of the ACME store first against Let's Encrypt's staging
  environment, then once for real, and switches with one restart; the old
  certificates stay live until then and are kept afterwards. With
  `rehearse_only` it only rehearses the renewal. Existing actions are
  unchanged.
- New [avahi](avahi.md): `deploy_avahi` restricts avahi-daemon to chosen
  interfaces (`allow_interfaces`), so a Docker host no longer announces its name
  on every bridge and veth pair. The default leaves the packaged configuration as
  it is.
- [dns](services/dns.md): new `ddns_local_name` lets the DDNS updater look up the
  host's mDNS name and report how long it has not pointed at the LAN address
  (`summary.local_name_mismatch_seconds`). Not set by default; the next deploy
  replaces the updater script and runs it once.
- [fractal_monitoring](services/fractal_monitoring.md): new
  `ZedConfig.scrub_pool_on_calendar` gives single ZFS pools their own scrub
  calendar as a drop-in of their timer. The default is empty and changes
  nothing. Before pinning an older commit, empty the setting and deploy once:
  older code neither knows the setting nor removes the drop-in.
- [graphyard](services/graphyard.md#vector-graphyardvectorconfig): Vector sends
  up to 500 metrics per request to Graphyard instead of 50
  (`batch_max_events`), so a host needs one or two requests a minute instead of
  five to seven. The next deploy of `graphyard_vector` rewrites the fragment
  and restarts Vector once. Set `batch_max_events=50` to go back.
- [systemd_unit_masks](base.md#root-linger): new `root_linger` keeps root's
  user manager running between logins, which saves its start and about 100
  journal lines per short root SSH login. The default leaves every host alone.
- [django_site](services/django_site.md#sentry-and-the-migration-probe): the
  read-only migration probe of deploys and dry runs reports nothing to Sentry
  any more. A dry run during another deploy of the same site could load a
  package while it was being replaced and send a false alarm. The site's
  services and the management commands of a real deploy report as before. No
  file on the host changes.
- [django_site](services/django_site.md#scheduled-management-commands): new
  `timers` run management commands on a schedule (a oneshot unit and its
  timer per command). A timer that leaves the config is removed by the next
  deploy. Sites without `timers` get no new files and no restart.
- **Breaking:** the Python servers of the metrics endpoints are retired;
  [metrics-httpd](services/metrics_httpd.md) (Rust) is the only one. Applies
  to `metrics_endpoint`, `torrent_vpn_metrics_endpoint`,
  `dns_metrics_endpoint`, the DDNS status endpoint, `thermal_monitoring`,
  `fractal_monitoring`, tailscale, openclaw, `os_apt_maintenance` and logyard.
  Their configs lose `httpd_impl` and the script's path (`server_path`,
  logyard `script_path`) and need `httpd_rust_version` and
  `httpd_rust_sha256`. `static_site`, `os_lifecycle` and `nfs_tls_status` keep
  their Python server and `httpd_impl`. The next deploy of an endpoint writes
  a unit file that names the versioned binary, removes the
  `metrics-httpd-impl.conf` drop-in, restarts the unit once and, when it runs
  and answers, deletes the old script.
  [Rollback](services/metrics_httpd.md#rollback).
- [Vaultwarden](services/vaultwarden.md#requests-kept-out-of-the-access-log):
  Traefik's access log no longer gets the tokens that clients send in the
  query: live sync (`access_token`), login with a device, attachment and Send
  downloads. One more router without access log lines takes these requests,
  with the same service and middlewares. The next deploy writes only the route
  file; nothing restarts.
- New [deploy_traefik_log_files](traefik.md#deploy_traefik_log_files): log
  rotation and the 0640 log file modes alone, for a host whose Traefik
  configuration is kept by hand.
- [django_site](services/django_site.md#paths-kept-out-of-the-access-log): links
  that carry a secret no longer reach a log. gunicorn's access lines have no
  request path, query or referer any more; they stay one per request, with
  status, size, client and user agent. Every site's route file gets routers
  without an access log for password reset links, signed values and `?token=`
  links, before only
  sites with `route.unlogged_path_prefixes`. That option now also works on
  Wagtail routes and with a frontend; `frontend.router` can no longer be
  `unlogged` or `unlogged-secure`. The next deploy of a site rewrites
  `gunicorn.sh` and the route and restarts the site once.
- [FastDeploy](services/fastdeploy.md#restarts-and-running-deployments): a
  restart no longer ends running backups and restores (`KillMode=process`).
  The deploy refuses while a deployment is open, unless
  `allow_open_deployments` is set. New optional
  `deployment_max_runtime_seconds` (`DEPLOYMENT_MAX_RUNTIME_SECONDS`). The
  restart of the first deploy after this change already uses the new unit.
- [software-live](services/software_live.md#rust-release-rollback-and-shadow) can run on
  Ubuntu 26.04: release `software-live-v0.1.4` has a third release
  variant `ubuntu26.04`, and the deploy recognises the system. 0.1.4 also takes in the
  unreleased move from chrono to jiff (reports change only for a leap second or a date
  after the year 9999) and newer crates. The APT helper of the `ubuntu24.04` archive does
  not start on 26.04, which has only `libapt-pkg.so.7.0`: follow
  [Host release upgrades](services/software_live.md#host-release-upgrades).
- Echoport runners: a file name with two dots in it (`a..b.jpg`) no longer makes
  a restore refuse the [whole archive](services/echoport_runner.md#member-names-in-an-archive).
  Only a `..` path component is refused, as before. Existing archives with such
  names can be restored once the runner is re-registered. Applies to all runners
  with their own template except GoToSocial, mail-db and django-chat-staging-db,
  which already checked this way.
- Echoport runners for Heis and Villa Kunterbunt: the backup's integrity check
  accepts only [exactly `ok`](services/echoport_runner.md#local-sqlite-online-backups).
  A Heis backup also fails when the database file is missing or empty; before,
  it saved a new empty database and reported success.
- Echoport runners on `marina_staging_backup.py.j2`: a backup fails when a
  [configured directory](services/echoport_runner.md#directories-in-a-marina-backup)
  is missing or cannot be checked. Before, it reported success with the
  database alone. Re-register the affected runners after updating the pin.
- [LiveKit](services/livekit.md#rotating-the-api-key): `accept_previous_key`
  lets the server accept the previous API key next to the new one while its
  clients move. Off by default; the files then stay as they are. `compose_app`
  gains `SecretMapping`, a config-file mapping of several secret-keyed entries.
- Echoport runners: a restore checks the new SQLite database next to the old
  one and then [switches by rename](services/echoport_runner.md#putting-a-restored-database-in-place-_restore_switchpyj2).
  Before, the generic runner overwrote the database and, when the copy broke
  off, started the service on the damaged file without a copy of the old one.
  A failed restore now puts the old data back; if that fails too, the service
  stays stopped. Applies to the generic runner, Vaultwarden, Home Assistant,
  Delve, Graphyard, Echoport, Villa Kunterbunt and Heis.
- The same runners and GoToSocial move a leftover rollback journal
  (`<db>-journal`) aside with the old database. Before, SQLite could apply it
  to the restored one. The old files stay as `<db>.pre-restore-<stamp>*` (Home
  Assistant: in `<site root>.pre-restore-databases-<stamp>/`, Heis: in its
  `restore-safety` directory) until an operator
  removes them. Re-register these runners after updating the pin.
- Echoport runners: a restore loads a PostgreSQL dump into a new database,
  checks it and then [switches by rename](services/echoport_runner.md#putting-a-restored-postgresql-database-in-place-_postgres_switchpyj2).
  Before, the runners dropped or emptied the live database first, and the
  staging runners could start the site on a half-loaded one. The old database
  stays as `<db>_pre_restore_<stamp>` until an operator drops it (on staging:
  `<db>_pre_restore`, until the next restore). Applies to FastDeploy,
  Weeknotes, Paperless and the four homepage and python-podcast runners.
- PostfixAdmin and SnappyMail runners: nginx and PHP-FPM stay stopped when a
  failed restore cannot be rolled back; before, they started on the half
  state. PostfixAdmin writes its rows in one transaction, and its rollback
  removes rows the restore added.
- [django_site](services/django_site.md#restore-switch): `restore_scrub` also
  installs `<unit>-restore-switch.service` and
  `<unit>-restore-switch-back.service`. Order after updating the pin: deploy
  the site, allow both units and the databases `<db>_restore` and
  `<db>_pre_restore` in the command guard's policy, re-register the runners.
- [nyxmon](services/nyxmon.md#recovery-notice): `notify_recovery` installs a
  timer that sends one Telegram message when a check that had alerted is ok
  again. `notify_delivery_retry_seconds` repeats an alert whose send failed.
  Both are off by default and then leave existing hosts unchanged.
- [LiveKit](services/livekit.md#where-recordings-go): `egress.yaml` now holds
  the S3 upload target below `storage`, where Egress reads it. The top-level
  `s3` was ignored, so a recording without storage settings in its request
  failed on a local path and never reached the bucket. The next deploy
  restarts `livekit-egress`, which ends running recordings.
- Echoport runner on `villakunterbunt_staging_backup.py.j2`: the backup now
  also copies a [hot rollback journal](services/echoport_runner.md#a-hot-rollback-journal)
  (`<db>-journal`), as the marina template does. Before, a backup after a crash
  in the middle of a transaction could hold that transaction's pages and still
  count as successful. Re-register the runner after updating the pin.
- Echoport runners on `marina_staging_backup.py.j2` and
  `villakunterbunt_staging_backup.py.j2`: a `-wal` or `-shm` file that cannot
  be copied now [fails the backup](services/echoport_runner.md#sqlite-files-copied-from-a-remote-host).
  Before, any scp error counted as "not found", and the archive could lack
  committed transactions. A file that does not exist is still skipped.
  Re-register these runners after updating the pin.
- [RustFS](services/rustfs.md#replication): a changed replication `endpoint` or
  `secure` updates the managed rule's target in place, so its ARN and the open
  entries stay. `traefik_peer_host` and `traefik_peer_clients` add an HTTPS
  router to the replica for its source only. RustFS 1.1.0 refuses targets on
  Tailscale addresses. `peer_hosts_entries` may also pin the monitor's
  `replica_endpoint` name.
- Pin uv 0.14.0 for the shared installer, Home Assistant, Paperless and
  MeTube. The new cache can reuse existing entries. macOS now uses system
  certificates by default. New Rust toolchain installs use rustup 1.29.4.
- Pin ApexCharts card 3.2.0 and GPS Timeline 0.1.3. The latter requires
  Home Assistant 2026.11 or later and limits manual purge to administrators.
  Keep the missing entity ID fix for the new archive.
- Pin RustFS 1.1.0 and its matching integration test image. Check erasure
  set widths before upgrading a multi-pool installation. The supported
  single-disk layout is unaffected by the new startup check.

- [Vaultwarden](services/vaultwarden.md) now removes both saved admin
  overrides when `admin_enabled: false`, restarts a still-open panel and
  requires the exact disabled response from Vaultwarden 1.37.5. The health
  and admin checks use the same path from the effective domain. Unreadable
  configuration stops the deploy. Planning checks port ownership before
  probing and allows package installation to recreate a missing service
  account for a restored configuration.

- [Voxhelm remote worker](services/voxhelm_remote_worker.md) now installs from
  Git and verifies the installed commit. Replace `voxhelm_remote_worker_package_version`
  with `voxhelm_remote_worker_package_commit` from Voxhelm main before deploying.

- The Mastodon selected-release deploy selects Node `26.15.1` when `.nvmrc`
  or an override resolves to a Node 26 release below that version, fixing
  CVE-2026-143945.

- Mail spam filtering applies an explicit `dkim_signing_enabled` setting
  without replacing independently managed signing configuration.
- The Tailscale metrics collector reads NVMe controller serials with
  `smartctl -i` and exposes `storage.nvme_by_serial` alongside the existing
  device-name index.

- [Graphyard](services/graphyard.md#private-dashboard) can provision a
  monitoring Viewer and deploy a separate health dashboard behind a
  source allowlist. The Echoport runner optionally snapshots its account
  database for independent restore.

- paperless (2026-12-18): Paperless-ngx 3.6.2 (was 3.6.1), a bug-fix
  release: no migration, unchanged lock apart from the project version,
  unchanged search schema (the release change still rebuilds the index
  once). Release digest from the GitHub asset,
  hashed locally. See "Paperless-ngx 3.6.2 upgrade" in
  `docs/services/paperless.md`. Takes effect with the paperless deploy.

- snappymail 3.3.3 (from 3.3.1; signed archive verified with the release
  key, SHA-256 equal to the GitHub asset digest): 3.3.2 fixes
  GHSA-m3v9-gh63-3jc8 (`encodeFileName` now encodes `#`, so independent
  IMAP accounts no longer share a settings directory) and turns on the
  outgoing HTTP client's `verify_peer` and `block_private_ips` by default;
  3.3.3 is a bug-fix release on top. A new `_mail_web/releases` manifest
  built like the earlier ones (the builder reproduces the 3.3.1 manifest byte
  for byte); 3.3.1 becomes `previous_only`, 3.3.2 gets no manifest. The
  builder masks group and other write from file modes: 19 files of the 3.3.3
  archive (`index.php`, JavaScript bundles) are `0666` upstream and install
  as `0644`; a test refuses such bits in every release manifest. No
  `application.ini` key, domain model or `setup.php` change; PHP 8.2 minimum
  unchanged.

- The protected Daybook runtime profile accepts the Mastodon and Telegram
  intake adapters.

- traefik_deploy: the default release is 3.8.3 (from 3.8.2; under the owner's
  standing approval for the 3.8 line). It fixes GHSA-jh7r-pf92-7jp8
  (Compress middleware memory exhaustion; the route templates use
  `compress`), GHSA-7vpc-68c2-vjw4 (TCP router TLS handshake without a
  timeout) and GHSA-h7j7-gm2j-mq6j (Ingress-NGINX provider), all high and
  affecting 3.8.2. Archive digests checked against the release's checksums
  file and the GitHub asset digests (amd64 `363fd1d4…`, arm64 `eba6d6d2…`).
  heis and verfuerth take it with their ordinary deploy and their
  `*_traefik_checksum`; the smoke VM provisions 3.8.3. No 3.8.3 migration
  item applies here (review in ops-control's `docs/TRAEFIK_UPDATES.md`).

- OpenClaw waits for the gateway after restarting it for Weeknotes changes
  for up to the configured startup budget (300 seconds by default). A
  listener that stays closed still fails the deploy.

- The protected Daybook runtime profile accepts `feeds.intake.v1` for
  the scheduled RSS/Atom intake.

- Graphyard can provision a private `graphyard_health` InfluxDB bucket and
  supply a dedicated Health Auto Export token from SOPS. The ingress role
  can expose the HTTPS receiver to explicitly allowed client networks.

- openclaw (2026-12-18, clanky-todos-abschalten): `openclaw_weeknotes_todo_enabled`
  (default `true`, unchanged bytes) turns the todo function of the weeknotes
  skill off. With `false` the deploy removes the `todo` and `snooze` command
  skills (their directories too), writes a `skill.json` with only `note`, makes
  the handler refuse `todo`, `reminder` and `snooze`, and removes every
  `weeknotes-reminder` cron job, disabled ones too (`openclaw_host.py cron`
  with `absent`; a failed removal fails the deploy). The reminder command may
  be empty then; `false` needs `openclaw_weeknotes_enabled: true` and a
  weeknotes skill not named `todo` or `snooze`. `/note add|find` stays. Takes effect at
  `just deploy-one openclaw` with the variable set. See
  [OpenClaw](services/openclaw.md#what-it-does).

- obs_daily (2026-12-18, steuerungssystem-deploybar): heartbeat probe for the
  coordination system. `ObsDailyConfig.work_app_db` enables
  `obs-daily-heartbeats.timer` (every two minutes): `obs_ctl.py heartbeats`
  reads, in a child running as the database directory's owner and read-only,
  when the work app last saw `coordinator`, each `watchdog-<host>` of
  `watchdog_hosts` (at most 16 hosts; longer lists fail validation) and the
  oldest registered topic coordination (times only, no topic names), and the
  status endpoint serves them as ages in the new `heartbeats` section, so Nyxmon on the work app's host notices a silent Mac
  or coordination even when the Mac's own coord-watchdog is down. The
  OpenClaw probe's owner drop and child pipe are shared helpers now
  (`_become_directory_owner`, `_report_from_child`), unchanged in behaviour.
  Takes effect at the next obs_daily deploy with `work_app_db` set; without
  it nothing changes.

- echoport runner (2026-12-18, steuerungssystem-deploybar): the generic runner
  `echoport-backup` (`backup.py.j2`) takes `ECHOPORT_ACTION=restore-scratch`
  for database targets without `backup_files` and archives with a manifest
  (others are refused before anything is written next to the live database;
  the archive is still downloaded and extracted on the work mount): it restores the archive's database into
  `<dir of the database>/.restore-scratch-<stamp>-<restore id>` as the
  target's restore owner (`runuser`, never root, no service stop, no live
  path), reads it back without following links, compares its SHA-256 with the
  archive and runs `PRAGMA integrity_check`, then removes it unless the
  request keeps it (new include `_restore_scratch_local.py.j2`). Successful
  backups report `capabilities: ["restore-scratch"]`. `GenericRunnerRegistration`
  gets `scratch_targets`: the registration sets Echoport's
  `scratch_restore_enabled` on those targets (`_echoport.enable_scratch_restore`,
  `files/echoport_scratch_flag.py`; never cleared). Live backup and restore
  paths are unchanged. Takes effect when ops-control registers the runner
  again (`just deploy-one echoport_backup_runner`); the runner golden digests
  change. See [the generic runner's scratch restore](services/echoport_runner.md#local-scratch-restore-in-the-generic-runner-_restore_scratch_localpyj2).

- openclaw (2026-12-18, obs-2026-12-18-2): the `weeknotes-md` skill sets its
  mc alias with `--api S3v4`. Without it `mc alias set` probes the signature
  version with GetBucketLocation and HeadBucket on a random bucket
  (`probe-bsign-*`), which RustFS on fractal answered with two `AccessDenied`
  every day at 09:00 CET. The alias step then makes no request: with the
  store unreachable a read reports the note as absent instead of failing at
  the alias (writes still fail). Takes effect at the next openclaw deploy (rewrites
  the skill's `handler.sh` and restarts the gateway for the skill change).

- echoport (2026-12-18, obs-2026-12-18-2): the backup account policy
  (`backup-account-policy.json.j2`) allows `s3:GetBucketObjectLockConfiguration`
  on its bucket. `mc cp` asks for the bucket's object lock settings before each
  upload; RustFS answered every backup run with `AccessDenied`
  (`GetObjectLockConfiguration`, about 65 a day on fractal) and now with "no
  object lock configuration", which it does not log. Bucket metadata only; no
  object access changes. Takes effect where the policy is written: the Echoport
  deploy renders this template; RustFS-declared per-target accounts take the
  document their caller passes (ops-control's `backup_accounts.policy` needs
  the same action) at the next RustFS deploy.

- rustfs (2026-12-18, obs-2026-12-18-1): `RustfsConfig.peer_hosts_entries`
  (`RustfsHostsEntry`) pins a replication endpoint's host name in
  `/etc/hosts` (appended when missing, refused on a conflicting line, never
  rewritten). RustFS's musl binary queries all resolv.conf nameservers at
  once, so a public fallback resolver's NXDOMAIN for a Tailnet name sometimes
  won and replication PUTs failed with `dns error`. Takes effect with the
  rustfs deploy of a source that declares entries.

- mastodon (2026-12-17): ready for Mastodon 5.0. Migrations run in upstream's
  two phases: pre-deployment (`SKIP_POST_DEPLOYMENT_MIGRATIONS=true`) before
  the restart, `db/post_migrate` after it (new host action `migrate_post`);
  before, one `db:migrate` ran everything while the old processes still ran,
  and 5.0's removal of `accounts.private_key` would have broken them until the
  restart. The Yarn step installs Corepack with npm when the selected Node has
  none (Node >= 25 no longer ships it; new field `corepack_npm_package`,
  default `corepack@0.37.0`). Docs: `services/mastodon.md`, "Build, migration
  and rollout".

- mastodon (2026-12-17): nginx answers a missing local media file under
  `/system/` with its own 404 (`try_files $uri =404`, as Mastodon's upstream
  `nginx.conf`) instead of passing it to Rails. A client that retried one
  missing custom emoji about 40 times a second had tripled production's load
  and multiplied its log volume. The template's `mastodon_nginx_cache_enabled`
  branch (default off) is unchanged. Docs: `services/mastodon.md`, "Build, migration and rollout".

- redis_install (2026-12-17): packages.redis.io signing key change. Redis
  revoked its old repository key as compromised and signs with
  `7D18B3118601AE8E7164060C1DAFBC586C45B649` since 2026-12-16; `apt-get update`
  failed with `NO_PUBKEY 1DAFBC586C45B649`. The new key ships with ops-deploy
  (`infra/files/redis-packages.asc`, fingerprint checked against the Redis
  APT page and by a test) and goes to `repo_keyring_path` (new default
  `/usr/share/keyrings/redis-archive-keyring.asc`, must end in `.asc`);
  `repo_key_url` and the host-side `curl | gpg --dearmor` are gone. Keyrings
  holding the revoked key are removed (`/etc/apt/trusted.gpg` only loses that
  key when it holds others; a host without `gpg` is refused), and
  `apt-get update` runs until it succeeded once with the new key (stamp in
  `/var/lib/ops-deploy/redis-apt-refresh`). New fields: `install_server` (false: only the repository, for a
  host whose Redis another deploy set up) and `repo_legacy_deb822_files`
  (removes an own packages.redis.io paragraph, parsed as deb822, from
  consolidated `.sources` files, with a `~` backup; another paragraph naming
  the repository is refused). Docs: `infra.md`, "Signing key".

- mail_relay (2026-12-17): SRS forward rewriting applies only to mail
  submitted on 587/465. `sender_canonical_maps` moved from main.cf to the
  `cleanup_submission` service in master.cf (which now exists whenever SRS or
  the spam discard is on); port-25 mail for the backend keeps its original
  envelope sender. Before, the backend (Rspamd on macmini) checked SPF of the
  SRS domain against the real sender's IP and failed every external message
  (`R_SPF_FAIL`, with few Received hops also `VIOLATED_DIRECT_SPF`), and DMARC
  could not use SPF. The reverse map stays global. `srs_enabled` now requires
  `submission_enabled`. Docs: `services/mail_relay.md`, "Which mail SRS
  rewrites".

- traefik_deploy, traefik_routine (2026-12-17): Traefik's log files are mode
  0640, owner root, group `log_group` (new field, default `adm`) instead of
  world-readable 0644: logrotate's `create 0640 root adm` for each new access
  log, a missing `access.log`/`traefik.log` created so before Traefik starts,
  existing ones and all archives (`*.1`, `*.N.gz`, `dateext`) fixed by one
  `find` over `access.log*`/`traefik.log*` (no operation when they match). A missing group is refused before any change.
  No restart; on transaction-managed hosts outside the core transaction.
  Docs: `traefik.md`, "Files carried over from the former roles".

- django_site (2026-12-17): `route.unlogged_path_prefixes` (default none)
  renders two more routers for the paths below those prefixes
  (``PathRegexp(`(?s)^<prefix>/.`)``, no percent escapes; `<fqdn>-unlogged-router`,
  `<fqdn>-unlogged-secure-router`) with the site's middlewares, service and
  TLS and `observability.accessLogs: false` (Traefik 3.3+), so login and
  invite links with a token in the path never reach Traefik's access log
  (nor Logyard, which ships it). Classic routes without a frontend only.
  Docs: `services/django_site.md`, "Paths kept out of the access log".

- nyxmon_site_checks, _nyxmon_json_metrics (2026-12-17): a stored
  `notification_suppression` block marked `maintenance_window` (written by
  Nyxmon's `manage.py maintenance start` while a deploy runs) is no drift when
  the desired check has no suppression of its own, and a write the deploy needs
  anyway keeps it until its `until` has passed. Before, the check upsert of a
  deploy ended the window it ran in. Docs: `services/nyxmon_site_checks.md`,
  "Maintenance windows".

- agent_user, agent_run_vibe (2026-12-16): a macOS update (studio, 27.3)
  recreated the `vibe` record with `PrimaryGroupID` 20 (`staff`), so the
  account and every process it started held `staff`. agent_user now treats a
  running process of the account whose credentials hold one of
  `forbidden_groups` as drift: `apply` restores the record, flushes the
  directory caches and ends such processes (`SIGTERM`, then `SIGKILL`; launchd
  restarts its jobs with the corrected groups), and `verify` fails on a
  primary group other than `gid` or on such a process. Forbidden groups are
  compared by GID everywhere (the isolation check too, so an alias name
  counts); a `gid` or managed group that is one of them is refused.
  `agent-run-vibe start` refuses (exit 69) while the account's groups include
  one of the new `forbidden_groups` setting (default as in agent_user). Docs:
  `services/agent_user.md` ("After a macOS update"),
  `services/agent_run_vibe.md`.

- gotosocial (2026-12-16): `traefik_unsigned_actor_peers` (default none)
  adds the router `gotosocial-unsigned-actor-get`. A signed `GET /users/<name>`
  whose `keyId` is on one of these peers reaches GoToSocial without
  `Signature`/`Authorization` and gets 401 at once. Before, GoToSocial first
  dereferenced the peer with signed requests, which the peer verified by
  fetching the actor again: a loop that ended only in 60 s timeouts. Without
  peers the route is unchanged. Docs: `services/gotosocial.md`, "Signature
  loops".

- dns (2026-12-16): `ForwardZone.insecure` (default `False`) renders
  `domain-insecure` for that zone in `05-forward-zones.conf`, so Unbound does
  not validate a private router zone under a signed TLD (`fritz.box` under
  `.box`) whose insecure-delegation proof cannot be fetched. Refused for the
  root zone. Without it the rendered file is unchanged (no restart). Docs:
  `services/dns.md`.

- agent_run_vibe (2026-12-16): new macOS module. Installs `agent-run-vibe`,
  a root-owned starter that runs one agent-run worker as the agent account
  (`vibe`) in its own launchd context: verbs `start`, `stop`, `status`,
  `collect` and `cleanup`, all input on stdin, fixed profiles (`codex-scout`:
  `codex exec --ephemeral --json -s read-only`; `claude-scout` prepared and
  refused until its token store exists), lane run names refused, a run record
  and audit lines for every call but `status`. Root never opens a path in the account's home:
  workspace, result files and cleanup go through a child running as the
  account. One sudoers rule (checked with `visudo` before and after it is
  installed) lets the configured caller run exactly these five verbs with no
  further argument. Every deploy verifies the rule and runs a self-check
  worker and a stop test without a model. Docs: `services/agent_run_vibe.md`.

- happy_agent (2026-12-15): `connection_reader` (default none) publishes the
  daemon's connection entry (id, name, Tailcat address and port, never the
  token) as `<install_dir>/<launchd_label>.connection`, owned by that
  account, `0400`, without ACLs, rewritten after the health check when it
  differs from the daemon's planned entry and after every converge. A deploy controller that logs in as that account without
  passwordless sudo (atlas: the owner) reads it instead of
  `sudo -n happy-agent-ctl connection --json`. Without a reader nothing
  changes; a stale entry is removed by the converge, and `enabled = false`
  removes it too.

- paperless (2026-12-15): no separate `fido2==1.1.3` install any more. With
  Paperless-ngx 3.6.1 it downgraded cryptography to 44.0.3, below the
  release's floor of 50, and every deploy repeated both installs, the full
  reindex and the restart of all four units. fido2 is now resolved from
  django-allauth. The next deploy repairs the environment (one last reindex
  and restart); later deploys find nothing to do.

- happy_agent (2026-12-15): `happy-agent-ctl health` prints the daemon version
  again: Happy Agent reports `version` in `GET /v0/health` as an object
  (`{"protocol": 36, "daemon": "2026.12.3"}`), which the tool showed as
  `api: ready (version ?)`; it now prints
  `api: ready (version 2026.12.3, protocol 36)` and still accepts a plain
  version string. Takes effect with the happy_agent deploy.

- happy_agent, happy_connections (2026-12-15): Happy Desktop connects to
  agent-account daemons without manual steps. New module `happy_connections`
  (macOS, owner side) writes one managed block of `[connections.<id>]` tables
  (name, Tailcat address, port, token; address and token from the deploy's
  secrets, on stdin only) into the owner's `happy.toml`, keeps everything
  outside its marker lines byte for byte, and checks each loaded connection
  through the owner's running daemon (`GET /v0/connections/<id>/api/v0/health`);
  an entry the daemon has not loaded yet prints the one owner step, a reload of
  Happy Agent from Happy Desktop. `happy_agent` gets `node_name` (default
  `connection_name`), set through `PATCH /v0/config` after the converge, since
  Happy Desktop labels a remote machine with its node name and shows its first
  letter in the connection rail; `happy-agent-ctl` gets `node-name [--check]`
  and `connection --json` (the address for the deploy controller, never the
  token). Takes effect with the happy_agent deploy (node name) and the new
  happy_connections deploy.

- django_site (2026-12-15): `route.cert_domains`, the certificate's names as
  `tls.domains` on every HTTPS router (first `main`, rest `sans`; each must be
  in the HTTPS rule). Empty by default, so existing routes render unchanged.
  Setting it changes the router, which makes Traefik order a certificate that
  failed while DNS still pointed elsewhere (docs/services/django_site.md,
  "Retrying a certificate order").

- homeassistant (2026-12-15): ApexCharts card 3.0.0 (was 2.2.3), a major
  release: cards without `layout` get the `modern` layout, a header with the
  series states and a new tooltip; `range_selector.navigation.step`/`max`
  are removed, `EVAL:` is deprecated for `[[[ ]]]`. Asset digest from the
  GitHub release, equal to the downloaded file. Dashboards that keep the 2.x
  look set `layout: classic`; the dashboard resource carries
  `?v=3.0.0`. Takes effect with the homeassistant deploy.

- paperless (2026-12-15): Paperless-ngx 3.6.1 (was 3.5.1). One new
  migration (`documents.0031`, OCR templates, new tables only), Django
  5.2.20, psycopg 3.3.8, tantivy 0.27 with index schema version 5 (same
  fingerprint; forces one reindex). Release digest from the GitHub asset,
  hashed locally. See "Paperless-ngx 3.6.1 upgrade" in
  `docs/services/paperless.md`. Takes effect with the paperless deploy; take
  a backup first.

- tests (2026-12-15): `just check` is green again when started without a
  locale (agent sessions, launchd). The USB replication and Syncoid prune
  tests failed at random there: Homebrew's bash on macOS, with no `LANG`,
  asks CoreFoundation for the default locale around a temporary `LC_ALL=C`
  in a forked subshell (`$(LC_ALL=C zfs ...)`), and that subshell now and
  then died with SIGSEGV (status 139). `tests/conftest.py` now sets
  `LANG=C` when neither `LC_ALL` nor `LANG` is set (what an unset locale
  means anyway), and the USB test and the lifecycle script helper, which
  build a child environment from scratch, pass it along. Also: the
  fish-safety sweep knows that `happy_agent_ctl.py` travels on protected
  stdin, and a mypy error in `tests/test_unifi_ops_admin.py` is fixed. Host
  scripts are unchanged.

- homeassistant (2026-12-15): GPS Timeline 0.1.2 (was 0.1.0-beta.3; tag
  commit 19787de, same SQLite schema version 2, needs Home Assistant
  2026.11) and Location Timeline Card 2.0.6 (was 2.0.5; a docs-only release,
  `timeline_card.js` has the same sha256). Upstream fixed the None config
  entry values in `__init__.py` in 0.1.0; the local fix now covers only
  `services.py` (`_find_entry`), keyed by the 0.1.2 archive sha256. Takes
  effect with the homeassistant deploy.

- rustfs (2026-12-15): RustFS 1.0.7 (was 1.0.6), a bug-fix release (scanner
  checkpoints and progress, heal, batch delete, STS) without configuration or
  disk migration. 1.0.7 refuses to start with a root access key under 3 or a
  root secret under 8 bytes. Archive digests from the release's SHA256SUMS,
  equal to the provenance subjects and GitHub asset digests; the binary
  digest is the archive's single member. The Docker test runs the 1.0.7
  image by digest. Takes effect with the rustfs and rustfs_replica deploys.

- shell_basics (2026-12-15): chezmoi 2.75.0 (was 2.74.2), checksums from the
  release's `chezmoi_2.75.0_checksums.txt`, equal to the GitHub asset
  digests. 2.75.0 encrypts new files with post-quantum age by default;
  decrypting existing files is unchanged.

- Toolchain pins (2026-12-15): uv 0.13.15 for the deployment selections
  (`UvInstallConfig` default, `HomeAssistantUvConfig`, `PaperlessUvConfig`,
  MeTube's explicit selection; was 0.13.10). No advisory; 0.13.15 lists
  CPython 3.15.3 and 3.14.11 in its own download catalog. The pinned catalog
  (`helpers.python.PYTHON_CATALOG_URL`) stays until every host's uv is
  0.13.15 or newer. Checksums from the release's `.sha256` files, equal to
  the GitHub asset digests. The downgrade tests use 0.13.16 as the newer uv.

- logyard (2026-12-15): Loki query limits. `Loki` gains
  `querier_max_concurrent` (default 6) and `max_query_parallelism` (default
  3, also written as `tsdb_max_query_parallelism`), so one broad search no
  longer holds every querier worker: on 2026-12-14 a regex scan over every
  host and several days made the health endpoint's queries time out for six
  minutes. `split_queries_by_interval` (`1h`), `query_timeout` (`1m`) and
  `max_query_length` (`721h`) are written explicitly with Loki's defaults.
  Changes `loki-config.yml` and restarts Loki with the logyard deploy.

- vibe_coding (2026-12-15): Neovim 0.13.0 (was 0.12.6) for
  GHSA-gx93-x2vq-27vj (medium: stack buffer overflow in the TUI client via an
  oversized `grid_line` cell sent by the server, 0.10.0 to 0.12.7), and
  lazygit 0.68.0 (was 0.66.3). Neovim checksums are the GitHub asset digests
  (the release has no checksum file), checked against the downloaded
  tarballs; lazygit's are from the release's `checksums.txt`. Takes effect
  with the vibe_coding deploy.

- happy_agent: further Claude subscription accounts for Happy Agent
  2026.12.3. That release has no `POST /v0/providers` (it answers `404
  not_found`, and its health reports no `providerAccounts`), so
  `happy-agent-ctl claude-token --new` could not add an account.
  `claude_accounts` (IDs such as `claude_2`, default none) now declares each
  further account in `happy.toml` as `type = "claude"` with
  `credential_isolation = true` and no credential; `claude-token --new`
  saves the setup token for the first declared account the daemon still has
  switched off (`PUT /v0/providers/<id>/token`, which writes it into the
  daemon-owned `runtime.toml`; the account turns on), and stops before
  reading a token when none is free. Choosing and filling an account runs
  under a lock (`~/.happy/agent/happy-agent-ctl.lock`), so two runs never
  fill the same account. The built-in `claude` account is never
  touched by `--new`. A daemon that does report `providerAccounts` still gets
  `POST /v0/providers`. A changed `claude_accounts` restarts the daemon like
  any config change.

- voxhelm_remote_worker: optional Cohere Transcribe 2 for batch jobs
  (`voxhelm_remote_worker_cohere_enabled`, off by default; needs voxhelm
  0.1.17). It adds the `cohere` extra to the worker install and
  `VOXHELM_COHERE_MODEL_DIR`/`VOXHELM_COHERE_TRANSCRIPT_MODE` to
  `worker.env`. The model is the control service's pinned revision: used in
  place from `voxhelm_remote_worker_cohere_model_source` (the Studio control
  service's copy), or downloaded into `voxhelm_remote_worker_cohere_model_dir`
  with each file checksum-verified before it replaces the old one. The
  deployment fails before the download when the installed worker has no
  mlx-audio, and the configuration refuses a pin before 0.1.17. Workers
  without the flag are unchanged.

- traefik_deploy: the default release is 3.8.2 (from 3.8.1; under the owner's
  standing approval for the 3.8 line). Bug fixes only, no advisory. Archive
  digests checked against the release's checksums file and the GitHub asset
  digests (amd64 `f2e544f0…`, arm64 `4ad6ad7f…`). heis and verfuerth take it
  with their ordinary deploy and their `*_traefik_checksum`; the smoke VM
  provisions 3.8.2. No 3.8.2 migration item applies here (review in
  ops-control's `docs/TRAEFIK_UPDATES.md`).

- agent_user: `orphaned_paths` deletes directories a deleted account left
  behind (e.g. the home of a removed service account) when the directory and
  everything in it belong to UIDs without an account record on the parent's
  file system; any other entry or a mount point in it, or a symlink or
  non-directory at the configured path itself, stops the deploy before
  anything is deleted. Deletion goes entry by entry without following links,
  each entry checked again right before it goes; missing paths are skipped.

- Mastodon: upgrade the nvm Git tag from v0.41.0 to v0.42.0 (tag commit
  `2c3c814`), which fixes ten advisories published on 2026-12-12, three of
  them high (GHSA-m832-vhw2-3vrr, GHSA-54hj-mm25-7846, GHSA-4gjg-3xjc-m52h).
  Upstream publishes no release assets or checksum manifest for this
  Git-based installation.

- mail_backend: Dovecot's `vsz_limit` for `service imap` rises from 256M to
  1G and `default_vsz_limit` from Dovecot's 256M to 512M. A 250 MB
  `dovecot.index.cache` of a 115k-message INBOX no longer fits into 256M, and
  its mmap failed with "Cannot allocate memory" (takes effect with the
  mail_backend deploy, which restarts Dovecot).

- agent_user (new, macOS): a separate, unprivileged account for coding agents
  (UID from 501, own group, no password, hidden, not in `staff`, `admin` or
  `com.apple.access_ssh`), its `0700` home with seed files created once, the
  removal of group and other permission bits on named paths of the owner, and
  an isolation check that every deploy runs as the account in its own launchd
  context (owner home, probe files, keychain, ssh-agent sockets, sudo,
  Homebrew, clipboard, other processes' environment). An older record of the
  same name is renumbered only from an explicit `replace_uid`, a home of
  another UID moved aside only to an explicit `legacy_home_archive`.

- happy_agent (new, macOS): a standalone Happy Agent daemon as a LaunchDaemon
  under such an account, from a pinned, checksum- and signature-checked
  release installed root-owned, with a managed `happy.toml` (API token from
  the secrets, Tailcat, Auto mode, Claude only through the Claude Code
  harness) and the root-owned `happy-agent-ctl` for health, Claude setup
  tokens, the Codex device login, the owner's connection entry and a selftest.
  It never replaces a `happy.toml` it did not write.

- vibe_coding: `agent_forwarding` (default `True`). `False` closes agent
  forwarding in the sshd Match block (and needs `sshd_hardening`), and git
  then reaches GitHub over HTTPS with the managed GitHub CLI login instead of
  the operator's agent.

- mail_backend: the spam learning pipe logs `skipped` instead of
  `failed (exit 0)` when Rspamd's learn condition declines a message because
  Bayes already puts it in that class.

- homeassistant: a deploy restarts Home Assistant when its running process
  started before the newest distribution in its virtualenv, even when this run
  changes no package. A run stopped after the package install (for example by
  a failed check_config) used to leave the old process serving frontend assets
  that were gone from disk until the next manual restart. A dry run lists the
  restart. Packages Home Assistant installs into the virtualenv itself at
  runtime also count, so such a host restarts once on its next deploy.

- homeassistant: the generated `configuration.yaml` no longer sets
  `lovelace: mode: storage`. Home Assistant 2026.12 removed the option, and
  `check_config` rejects it; storage mode is the default. Existing hosts keep
  their file while `overwrite_config` is false.

- mail_backend: the spam learning Sieve scripts compile on a real Dovecot.
  `sievec` treats every script as personal and rejected `vnd.dovecot.pipe` and
  `imapsieve` there; the deploy now compiles them with a throwaway
  configuration that adds the global-only `vnd.dovecot.pipe` and
  `vnd.dovecot.environment` to `sieve_extensions` for that compile.

- mail_spam: `bayes_autolearn` (default `true`, unchanged) can turn off Rspamd's
  Bayes autolearn, which on a small host fills the ham class with monitoring
  probes until ordinary mail looks like spam. `bayes_training` (default
  unset) runs a one-shot training from Dovecot mailboxes once per `id`,
  optionally after backing up (`rspamadm statistics_dump`, one verified dump
  per attempt, never overwritten) and deleting the Bayes statistics; a dry run reports how many
  messages each source selects.

- mail_backend: `spam_learning_enabled` (default `false`) lets Rspamd learn from
  users through Dovecot IMAPSieve: moving a message into Junk learns it as
  spam, moving it out (not into Trash or another
  `spam_learning_ignore_mailboxes` folder, which may be `[Gmail]/Spam`) as ham. Its files carry a marker line;
  files without it are neither replaced nor removed.

- mail_spam: `composites` (default unset: `local.d/composites.conf` is left
  alone) writes Rspamd composite rules, each a name, a symbol expression, a
  score, an optional description and a policy (default `leave`, keeping the
  combined symbols). Like `neural.conf`, a `composites.conf` without the line
  `# Managed by ops-deploy: mail_spam composites` stops the deploy instead of
  being replaced.

- Homelab backups share the restore lock. Offline backups leave an inactive
  or failed service down and attempt to restart a previously active service
  even after a stop or SQLite copy error.

- The manual Home Assistant backup and restore commands now exclude each other
  during source copies, writing restores, health checks and rollback. Dry runs
  remain independent. Schedule Echoport runs separately because its runner
  does not take this lock.

- Home Assistant backups require a data source and record deliberately empty
  directory copies. Restore preserves live state for missing sources and
  ambiguous empty directories in older backups.

- Home Assistant and Nyxmon restores select `latest` reliably in large backup
  directories, skip hidden files, break modification-time ties by filename, and
  report search errors.

- Nyxmon restore now rolls back the main and monitor unit files alongside the
  site, including removing newly introduced definitions. A unit rollback or
  daemon-reload failure keeps writers stopped and retains the safety copies.

- Home Assistant restores stop managed services before copying the rollback
  snapshot, preserving writes made during shutdown. A failed stop or safety
  copy resumes previously active services and leaves live files in place.

- Home Assistant, Homelab and Nyxmon restores now copy changed files in selected
  directories even when their size and modification time match the archive.

- Homelab and Nyxmon restores now require complete SHA-256 manifests by
  default, including during dry runs. Legacy archives can use the existing
  explicit checksum opt-out.

- Homelab restore restarts a previously running service if its pre-restore
  copy fails and reports a failed start. Partial copies retain an `.incomplete`
  suffix. A failure during live writes leaves the complete copy for manual recovery.

- SnappyMail restore checks now validate the archive even when the data
  parent is missing. They report the incomplete target preflight and exit
  nonzero without creating the parent or touching services.

- Manual SnappyMail backups publish the archive only after packing, permissions
  and any manifest succeed. Concurrent writers and name collisions fail
  without replacing a backup. Retention matches the exact generation names.

- USB replication now mounts only transfer filesystems and their parents on
  the confirmed drive. An incomplete listing or failed mount stops that
  drive before replication and records a failure.

- SnappyMail backups with `stop_services=True` abort before archiving if a
  service cannot be checked or stopped. They attempt to start all previously
  running services and report any start failures alongside archive errors.

- Forced and fallback offline Work App backups preserve committed SQLite WAL
  changes even when a reader keeps the WAL open. Commits by another process
  cannot restart the copy.

- Manual Work App restores now validate the staged SQLite database during a
  dry run and before stopping the service for a live restore.

- Manual Work App restores preserve installed static files when a backup skipped
  them or a legacy archive contains only an empty static directory. New backups
  can also restore a deliberately empty static tree.

- Manual Work-App backups reserve their snapshot directory and publish the archive only
  after packing succeeds. An interrupted backup leaves the previous archive available to restore.

- APT maintenance now reports failed kernel checks through the Python and Rust
  endpoints and Nyxmon. Rust hosts need a metrics-httpd artifact containing
  this change and its updated ops-control pin (0.1.2 omits the error; released as
  `metrics-httpd-v0.1.3` from `87e42eaa`, README release table). The reboot marker still works during a query failure.

- The backup collector keeps publishing snapshots and USB rotation ages when a
  USB replication result is corrupt. The report identifies the invalid field.

- The daily observability report uses Nyxmon observation times so late-arriving
  results cannot hide a current failure or revive an old one.

- Manual and Echoport Minecraft restores now share the per-server backup lock through
  rollback and restart. Re-register the Minecraft Echoport runner when updating.

- Every Echoport backup runner rejects an unknown, empty or differently spelled
  `ECHOPORT_ACTION` before starting a job; most of them ran a backup instead.
  Omitting it still starts a backup. The check is shared (`_action.py.j2`).

- Disabling llama-server and removing Ollama now require launchd to confirm that
  the configured system job is absent before deleting files, even if its plist is missing.

- Delve restore now removes newly installed environment, unit and Traefik files
  during rollback when they were absent before the restore. A failed removal
  keeps the safety snapshot for manual recovery.

- OS lifecycle preserves unreadable APT first-seen history and reports update ages
  as unknown until collection can use the history again.

- Drive fan control refuses to start or stop on an unreadable or malformed ownership
  record. It preserves the file and reports unknown BMC control for supervised recovery.

- Sanoid timers explicitly target the configured snapshot service. Deploys check
  the loaded target and reject timer names that they would also disable.

- MeTube retries interrupted environment and unit changes after the download queue clears,
  reloading systemd before activation when the unit changed.

- Manual Minecraft Java backups require RCON confirmation that automatic saving
  is disabled before archiving. If the server does not confirm saving is enabled
  again, the job reports a failure and keeps any completed archive. Concurrent
  manual and Echoport backups of the same server share a host-local lock.

- Manual Minecraft Java backups require a regular `level.dat` in the configured world
  and store hardlinked files as independent regular entries that restore can read.
  The restore check reads each archive before it gets its final name.

- Interrupted systemd APT maintenance runs now report failure to monitoring, even
  with a recent successful run. Recorded step results and the last success are retained.

- The OS lifecycle collector reports APT as unknown when it cannot read an
  installation line and preserves the age of pending security and third-party updates.

- The OS lifecycle pull preserves each host's last plausible report when the collector clock jumps
  ahead or its report timestamp goes backwards. A valid pull replaces a future-dated legacy cache.

- Local Syncoid replication prepares each job immediately before its transfer.
  After a failed transfer systemd runs no preparation or transfer command of the
  later jobs, and a later preparation failure keeps the transfers that already
  completed. Configuration now rejects pruning that would overlap an earlier
  transfer in the same unit.

- USB bookmark rotation preserves the previous drive record and all source
  bookmarks when a target is empty but its source still has a generation to anchor.

- Recursive Syncoid conflict pruning now checks every dataset pair before deleting
  snapshots, so an unreadable child preserves snapshots across the job.

- USB snapshot retention preserves a target snapshot when its source snapshot
  has been renamed and stops before pruning if Syncoid needs the matching name restored.

- Enabled USB replication policies now reject job and snapshot retention targets
  outside the configured USB pool during inventory validation.

- USB replication checks every retired target before deleting the first one.
  An ambiguous dataset lookup or unreadable source pool preserves the USB copies
  and fails the drive’s run.

- Fractal’s periodic Netplan guard reports a persistent wrong gateway, device,
  DHCP default or extra IPv4 default in the service journal. Route drift alone
  does not restart networkd.

- Graphyard ingress: `POST /v1/metrics` from outside `internal_ip_ranges` has its
  own router (`graphyard-ingest-ext`), still behind basic auth, that closes the
  connection after each response. A Vector producer that connected to the public
  address before its tailnet was up kept that connection and lost every batch
  with 401; now it resolves the name again and reaches the internal router.

- Traefik publishes the host archive only after packing succeeds. An interrupted
  backup leaves the previous archive available to `latest`, and an occupied
  archive name stops publication without overwriting the existing backup.
  Concurrent runs with the same name also stop before copying into another
  run’s payload directory.

- Traefik ACME restore now rejects an unreadable JSON store or a non-object
  before staging in both dry runs and restores, preserving the live file.

- Certbot and Traefik publish controller-side backup archives atomically after download.
  An interrupted fetch leaves the previous restore candidates intact.

- These deploys hand venv directories that another user owns (a `__pycache__` root
  wrote) to the service user before uv replaces packages or the venv, as the
  Daybook Operations API does since c6dff4a: the `uv_sync` callers (archive,
  echoport, fastdeploy, mailgun_relay, nyxmon, toyweb, weeknotes_home, work_app),
  metube, opaq_app, haushalt and paperless. Without it a Python change stopped
  with the venv half removed.
- The Daybook Operations API restarts a unit that runs but is not enabled when its
  source, dependencies, configuration or Python change. Enabling it counted as a
  start before, and the old process kept running.

- Certbot restore refuses a cut or damaged archive (missing tar end marker,
  broken compression footer, data or padding behind an xz stream) and live
  certificate references that do not resolve to archived files, before staging.
  A certificate path that exists only as a parent directory counts as unresolved.

- Samba Time Machine now checks that the configured `required_dataset` backs
  the share path before planning changes. An unmounted dataset with a leftover
  directory now stops the deploy.

- Nyxmon site-check reconciliation now defers the whole batch when a changed
  definition belongs to a check an agent is processing. Retry after the
  reported check ID finishes. Matching definitions keep their active leases.

- The software estate publisher recovers a completed outbox report after a stop
  between publication and temporary-name cleanup. Ambiguous files stay available
  for manual reconciliation.

- Software-live deployment checks require boolean freshness and observation flags. Shadow
  verification validates age metadata before comparing against either production observation.
  The endpoint check runs before the release pin moves, so after a rejected answer
  the pin still names the last verified release.

- The Daybook Operations API runs on CPython 3.15.3 (from the series 3.14, a
  fixed `--python 3.14` that the daybook services' move had missed). The new
  `python_version` is installed for the service user from the pinned uv catalog
  before the frozen sync, which then replaces the venv and restarts both units.
  Root-owned bytecode in the venv is handed to the service user first: it
  stopped the replacement half way.
  Needs a Daybook revision whose lock has cp315 wheels for psycopg and greenlet
  (`4f02833` or later).

- Mastodon backups reserve their generation before stopping services. A name
  collision preserves the existing backup, and an interrupted tar write stays
  out of restore selection, fetch and retention. The complete archive is
  published before its payload directory; if that directory cannot follow, the
  backup fails and the archive stays.

- Mastodon backups verify all configured writers are stopped before copying data,
  restore only previously active units and report a failed start or a unit that is not active immediately afterwards.

- Mastodon restore stops before service downtime when it cannot confirm whether
  the target database exists. It reads the entire safety dump before dropping
  an existing database and skips the drop on a first restore.

- DDNS keeps publishing status after a clock rollback or a damaged history
  field. A public mismatch with an unknown start is timed from the current check.

- DDNS leaves public verification unconfirmed when automatic NS discovery
  fails at a child. It uses the parent only after an empty NS answer and keeps
  successful provider updates in the status.

- Thermal monitoring now publishes fresh neighbouring readings when a chip
  returns malformed data or an lm-sensors or IPMI command times out.

- Mastodon restore checks now unpack each archive in its own directory. Overlapping
  checks clean up independently and report the retained path when cleanup is disabled.

- Photos offload: the protected-checkout check admits a tracked sibling
  symlink (target a plain name in the same directory that is a protected
  regular file)
  (Daybook main has carried `services/haushalt/CLAUDE.md -> AGENTS.md` since
  after 2026-10-30). Before, every install from current main stopped with
  `photos_source_checkout_unsafe` after the checkout had already moved.
  Any other link (a target with a `/`, a directory, another link, a missing
  file, or a link under `.git`) is still refused.

- The daybook services (operations_runtime, photos_archive_sync,
  photos_offload, sessions, voice_memo_attention, voice_memo_inbox) default to
  CPython 3.15.3 (from 3.14.10). Every step that may install a missing
  release (the managed `uv python install` and the syncs that download)
  reads the pinned uv download catalog, which uv 0.13.x lacks for 3.15.3.
  The attention, inbox and runtime-observer interpreter checks accept the
  pin's own minor (`bin/python3.15`) instead of a fixed `python3.14`, and the
  attention and inbox declarations accept any exact patch release.
  Roll out only from a Daybook revision whose lock has cp315 wheels on macOS
  (bitarray 3.12.5, markupsafe 3.0.4, PyYAML 6.0.4, xattr 1.3.1, greenlet
  3.5.6): the frozen syncs install the declared lock, and greenlet 3.5.3
  segfaults in Playwright's sync API under 3.15.3.

- The Voxhelm remote worker's Parakeet CLI (parakeet-mlx 0.5.3) defaults to
  CPython 3.15.3 (from 3.13). A release pin is installed into the service
  user's managed uv store from the pinned uv catalog, and an install or
  replacement of the tool runs `uv tool install --managed-python`, so it does
  not land on Homebrew's python@3.15 (a tool already there is kept). All its dependencies (mlx, numba, librosa) have cp315 wheels;
  a transcription with the pinned model matched the 3.13 output.

- MeTube defaults to CPython 3.15.3. Before staging, `ensure_python` installs
  the release for the `metube` user from the pinned uv catalog, which uv
  0.13.10's built-in catalog lacks. The stage and live syncs then use it, and
  the live sync replaces a venv on another Python.

- The shared layer is below its size cap again (1,672 of 1,700 code lines; it
  had grown to 1,766). `helpers.python_runtime` and `helpers.python_security`
  moved to `services._python_runtime` and `services._python_security`; only
  service deploys import them. Deploys run the same commands as before.

- NFS-over-TLS monitoring now raises the critical mount alert when another mount
  covers the path to the configured share or the mount hierarchy is ambiguous.

- Nyxmon now reports a damaged local pack, triage or launchd measurement as stale
  while continuing to serve the other observability checks. The next valid
  report replaces damaged fields. A launchd or triage file that is no JSON
  object still needs manual repair.

- Nyxmon now measures Time Machine report age from the probe timestamp. A
  delayed or repeated idle report can no longer clear a newer backup stall.

- The unit-loop status keeps confirmed loops from healthy hosts when another
  host returns malformed Loki streams or rows. The coverage warning names
  the affected host.

- The RustFS replica now keeps its parity marker at the last confirmation when
  the heartbeat reports different tolerances from the local job. The probe
  reports the policy mismatch through the existing parity grace period.

- A local marker or status write failure on the RustFS replica now fails the
  probe and identifies the affected job. Later jobs still publish their results.

- Fractal’s backup collector recovers from malformed cached reports. During quiet
  hours it probes only local datasets missing usable snapshot evidence.

- Generic Echoport restores now verify the registered target, database image and
  additional paths before stopping the service or removing SQLite sidecars.
  Backup and restore refuse an additional path that holds the database.

- The generic Echoport runner fails the backup before upload when a registered
  additional path is missing, is a symlink or cannot be copied.

- A failed `uv sync` is repaired by the next deploy. After an interpreter
  upgrade that replaced the venv and then failed, every trigger of the sync
  looked unchanged, so nyxmon, archive, weeknotes_home, echoport, toyweb and
  chesslab skipped it and ran on an incomplete venv. `uv_sync` now also asks
  `uv sync --check` while planning; fastdeploy and work_app use that instead of
  their own checks.

- The RustFS replication monitor stops a bucket listing on a repeated continuation
  token. It reports the side and page, skips that heartbeat and continues with
  the next job.

- Delve restores verify the archive's database before maintenance, then stop
  the discovery timer, its collector and Delve and confirm each stop before
  the safety snapshot, so the snapshot holds the last committed transaction.
  A failed stop or snapshot leaves the live database untouched and resumes
  the previously active units; after a restore or rollback the runner starts
  only units that were active before (a resumed timer may still run the
  collector on its schedule).

- USB snapshot retention now stops before pruning when the source or target
  inventory is unreadable. A first seed can proceed when ZFS confirms the
  target dataset is absent on a readable pool.

- Delve restores retain a private safety snapshot for manual recovery after
  an interrupted replacement or failed rollback. A failed rollback stop or
  file copy prevents the runner from starting Delve on that data. SIGTERM and
  Ctrl-C end a restore through this failure path; the final stop of a Delve on
  unconfirmed data ignores both signals.

- CPython 3.15.3 for homelab, weeknotes_home (from 3.14), echoport, nyxmon
  (from 3.13), archive, graphyard and toyweb (from 3.12): their
  `python_version` defaults are now `"3.15.3"` (field pattern
  `python_runtime.PYTHON_PIN_PATTERN`), with the explicit install step the
  chesslab/fastdeploy/work_app change introduced: `ensure_python` installs the
  release for the service user from the pinned uv catalog before the venv is
  replaced or synced, and the sync is gated on it. `ensure_python` and
  `python_present` take the uv binary (`uv=`, default `/usr/local/bin/uv`;
  homelab passes its `uv_path`). nyxmon, weeknotes_home and
  toyweb re-sync a venv on another Python without a source change
  (`uv_sync(..., force=venv_python_differs(...))`; `uv_sync` gained `force`
  like `uv_sync_as_user`); homelab, echoport and archive compare the whole
  release in their own venv checks (`pin_matches`). homelab and graphyard
  pass `--python` to `uv sync` and its check, so a `.python-version` in the
  synced source no longer decides the interpreter; homelab syncs a venv it
  just created without the planning check; graphyard runs its dependency dry
  run right before every sync, against the new source (`uv sync --python`
  replaces the venv before it resolves the lock), skips the planning dry run
  when the interpreter is installed during the run or a source change is
  planned (the old checkout might reject the pin), and counts a planned
  environment replacement as work even when uv also prints `Would make
  no changes`. Paperless stays on 3.14: paperless-ngx 3.5.1 pins
  `tantivy~=0.26.0`, which has no CPython 3.15 wheels. mailgun_relay stays on
  3.14: its Python relay is the preserved rollback runtime, and PyYAML 6.0.4,
  the first with cp315 wheels, merges keys before the relay's duplicate-key
  check.

- RustFS replica probes preserve both markers when a heartbeat leads the replica clock by more than 60 seconds. The status endpoint flags existing markers beyond the same tolerance.

- NFS-TLS status reports both certificate validity dates and flags certificates
  before their start time, including in the overall status.

- Weekly APT maintenance now reports `stale_kernel` for Debian 13
  `+deb13` kernel images, including cloud kernels, even when the reboot
  marker is absent. Each status snapshot uses one reboot observation.

- A competing APT maintenance start now reports the skip on stderr and exits
  with 75. The endpoint keeps the lock holder's result. First-deploy state
  initialization uses the same lock.

- fractal_monitoring treats USB replication success times without a timezone or
  more than one minute ahead of the collector clock as unknown for both overall
  protection and per-drive rotation.

- OS APT maintenance now treats a partial index download as a failed update.
  This stops the weekly run before the upgrade and makes the daily refresh unit report failure.

- OS apt maintenance drains stdout and stderr with bounded memory. Invalid UTF-8
  preserves the command exit code, and timed-out steps retain their diagnostics.

- chesslab, fastdeploy and work_app default to CPython 3.15.3 (from 3.14).
  `python_version` takes a release (`3.15.3`) or a minor series. The new
  `helpers.python_runtime.ensure_python` installs a missing release for the
  service user from the pinned uv catalog before the sync, and a venv that
  runs another Python than the pin is re-synced (work_app removes it first,
  as before) even without a source change; a release pin compares the whole
  release. chesslab's `verify_only` reports such a venv as pending.
  `uv_sync_as_user` takes `force`. Takes effect with
  `just deploy-one chesslab|fastdeploy|work_app`.

- django_site: `app.install_python` installs the exact `app.python` for the
  service user (`uv python install --no-bin`) before the dependency sync when
  uv's managed store lacks it, also for a sync with `UV_PYTHON_DOWNLOADS=never`.
  The install reads uv's download catalog at astral-sh/uv `d228b22`
  (`helpers.python.PYTHON_CATALOG_URL`), the first with CPython 3.15.3; no uv
  release lists it yet (0.13.14 ends at 3.15.2).

- The RustFS replica probe reports incomplete or contradictory positive heartbeats
  as critical and preserves the last confirmed parity marker until recovery.

- Echoport runners using the external work mount now protect active backup,
  restore and UniFi credential directories from retention cleanup with a
  process-held lock. Re-register these runners after updating the pin.
  Legacy directories need manual cleanup once older jobs have finished.

- Homelab and Nyxmon restores now reject overlapping directory copies, including
  symlink aliases. Both dry runs and live restores name the conflicting archive
  directories before stopping services or copying live data.

- Echoport local SQLite backups now fail if the source disappears before
  a backup attempt. The shared integrity check also rejects a missing file.

- FastDeploy Echoport restores also stop the restore when a writer started
  and stopped again during the safety snapshot (its last start time changed,
  not only its state). An interrupt after the writers were started again on
  restored data now stops them, as an interrupt after any data change does,
  also while the failure is reported and during rollback. Graphyard Echoport
  restores apply the interrupt handling in these phases too: units go down
  while a component still holds restored data. Both keep the safety snapshot
  after an interrupt that follows a data change.

- The RustFS replication status endpoint closes each status file exactly once.
  A close that reported an error was retried and could close a descriptor
  another request had opened meanwhile.

- Minecraft Java backups (the Echoport runner and `just backup`) count
  `save-all flush` as confirmed only when its answer ends with "Saved the
  game". An earlier confirmation followed by a save failure now fails the
  backup instead of archiving an unflushed world.

- Homelab and Nyxmon restores accept an optional directory's `include_*` flag
  only as `true`, `True` or `TRUE` (or the matching false spellings), and read
  `metadata.yml` only in the one-line form the backups write. A spelling such
  as `TrUe`, or any line that could hide or repeat the flag (multi-line or
  escaped values, quoted, explicit, aliased or tagged keys, CR or other line
  breaks), now skips the directory instead of restoring it with
  `rsync --delete`.

- Each Traefik restore extracts into a private directory below `staging_dir`
  and cleans up its own files. Concurrent ACME publications in the same
  destination directory report a busy lock and can be retried.

- Syncoid and USB replication now stop when configured partial-receive cleanup
  cannot inspect the target, abort a pending receive, or run its helper. The
  USB replication deploy installs the helper when a job enables the cleanup.

- DDNS compares A and AAAA records by address at the provider, on read-back
  and at each authoritative nameserver. Equivalent IPv6 spellings no longer
  trigger updates or public mismatch alerts.

- Traefik ingress capture and verification require a measured SHA256 leaf
  fingerprint for each successful HTTPS request when fingerprinting is enabled.
  Reinstall the updated probe when preparing the next maintenance transaction.

- Drive fan control continues polling healthy disks when a spinning disk returns
  incomplete SMART data. Repeated read failures trigger the configured fan fail-safe.

- The RustFS replication endpoint now reports status and marker read errors per
  job. Healthy jobs remain visible when a neighboring job has a file error.

- Homelab and Nyxmon restores report and skip excluded or ambiguous archive
  directories, preserving live files, modes and ownership. An explicitly
  included empty directory still follows the configured deletion policy. A
  missing skipped directory is created empty so the units still start.

- Minecraft Java Echoport backups confirm the world was flushed and resume
  automatic saving after copying world and runtime data. An unconfirmed
  resume fails the backup before archiving or uploading.

- Manual Nyxmon backups now share the restore lock and restart only services
  they stopped. Services already down for maintenance stay down.

- FastDeploy Echoport restores stop the writers before the safety snapshot,
  confirm they stayed inactive through it, and verify writer shutdown and the
  snapshot again before rollback. Failed or interrupted recovery reports file,
  database and writer status and keeps the private snapshot on the encrypted
  work mount for manual recovery (`fastdeploy-backup`, `weeknotes-home-backup`).

- Graphyard Echoport restores stop the units before the safety snapshot and
  stop before any write when a unit ran meanwhile. They recover previously
  active units after a partial stop or an early interrupt and retain the
  private safety snapshot when rollback is unconfirmed or the run is
  interrupted after a write. The failure result reports the recovery path and
  unresolved components. FastDeploy restores also restart their writers after
  an interrupt before any data change.

- Minecraft Java, UniFi and Home Assistant Echoport backups now use a
  target-scoped object key when the key prefix is empty or missing. Separate
  runs in the same second keep separate archives.

- Manual Homelab, Nyxmon, Home Assistant and Paperless backups now include
  nested files named `manifest.sha256` in their checksums. A listing, sort or
  checksum error stops the backup before it publishes the manifest or packs the archive.
  Home Assistant and Paperless restores skip only the root manifest's own entry
  and refuse malformed manifest lines or a manifest with a NUL byte.

- Restore uploads check the whole backup directory for supported, non-hidden
  archives. A name collision stops publication and preserves the existing file.
  Failed publication keeps staging for inspection before retry.

- Syncoid conflict pruning now checks both snapshot inventories and their GUIDs
  before deleting anything in a dataset pair. An inventory or deletion error
  stops the replication pre-start step.

- USB replication records a drive failure when the final pool or device lookup
  fails or identifies another drive. Only a verified pool is unmounted and exported.
  A freshly imported pool must be on the drive and its GUID readable before
  replication starts; the import mounts nothing before these checks.

- Minecraft Java Echoport restores stop the server before copying its world. A
  failed rollback reports the private recovery directory and keeps its contents.

- USB replication rejects retired targets that nested recursive jobs map to
  different source datasets. The inventory error identifies the conflicting jobs.

- A failed UniFi Echoport restore reports the MongoDB rollback outcome and which
  files need manual recovery. If MongoDB rollback fails, the runner keeps the
  pre-restore dump on the encrypted work mount and reports its path. Once MongoDB
  was replaced, UniFi starts again only on a rolled-back database.

- USB rotation keeps capacity with the drive that supplied the measurement.
  The replication writer preserves damaged status files for diagnosis and
  Fractal monitoring ignores cached measurements with unknown ownership.

- Nyxmon restore stops writers before taking its site snapshot and keeps the
  copy on failure, including when Django or HTTP verification fails. Restores
  of one host are serialized by a root-only lock in `/run`, each run unpacks
  into its own staging directory, and the snapshot is placed beside the
  resolved site directory.

- Home Assistant restore reports incomplete rollback steps and keeps both safety
  snapshots for manual recovery, even when rollback cleanup is enabled. The
  rollback copies no state back while a unit refuses to stop, and compares
  file contents, so a same-size file with an unchanged mtime is restored too.

- Homelab, Nyxmon and Home Assistant backups publish the archive only after tar
  succeeds. A name collision preserves the existing archive and fails the backup.
  Each run claims its snapshot directory atomically, so a second run with the
  same timestamp stops before writing into it.

- Nyxmon and Homelab SQLite backups include committed WAL data and verify the
  snapshot in both online and offline mode. A failed Homelab restart aborts
  the backup before archiving. The Homelab backup needs `sqlite3` and
  `runuser` on the host and checks for them before it stops the service.

- Homelab and Nyxmon check archived SQLite databases before stopping services,
  including during a dry run. The staged database must be a nonempty regular
  file that resolves inside staging, without archived `-wal`/`-shm`/`-journal`
  files next to it; Nyxmon requires this even with `verify_sqlite` disabled.
  With verification enabled, a missing `sqlite3`, a file without the SQLite
  header or a failed integrity check also aborts the restore (the check
  ignores `~/.sqliterc`). Both restores now copy the archived database beside
  the live one first and only then remove the replaced database's
  `-wal`/`-shm`/`-journal` files and rename the copy into place, so a failed
  copy leaves the live database and its WAL untouched. A symlink or other
  non-regular file at the database path or one of those companion names
  stops the restore before anything is replaced.

- Homelab restores unpack each archive in its own staging directory. A second
  writing restore on the host exits before stopping Homelab (one root-only
  lock per host). Dry runs can overlap. A restore reserves its pre-restore
  copy before stopping Homelab and refuses an existing one with the same
  timestamp, a staging base whose path other users could replace, and a
  group- or other-writable `staging_mode`.

- Local snapshot retention now reports a backup failure and preserves every
  snapshot if listing or sorting the retention records fails.

- Home Assistant restore checks staging space before unpacking and the remaining
  site space afterward. Missing `config` or `data` directories, and snapshot
  directories (including Thread/Matter directories selected for restore) that
  are symlinks or files, fail validation in both dry runs and live restores
  before services stop.

- qBittorrent preferences retain their configured scalar types, including
  integer 0 and 1. Probe and apply now flag unexpected types. Only
  `save_path` and `temp_path` tolerate trailing slashes.

- Compose app Servarr item steps now report the object IDs when a requested
  match is ambiguous and stop before writing any tags or items in that step.

- OS lifecycle pulls keep the last dated report and successful pull time when
  a host sends a missing or invalid `generated_at_epoch`.

- `just test-changed` recovers from malformed import cache records and reuses
  the valid records when selecting tests. A Python file that does not parse
  now selects the whole suite instead of a selection that may miss its tests.

- MeTube rebuilds and publishes the frontend when `ui_build_configuration` changes
  at the same Git commit. Existing commit-only stamps trigger one rebuild on upgrade.

- The macOS SSH tunnel controller now reports launchctl query failures. A stop
  confirms that the named job is absent, including after a concurrent unload.

- NFS TLS status now marks the trust check and overall report unhealthy when
  the configured CA file or the bundle visible to tlshd is empty or malformed
  (as GnuTLS reads PEM) or holds a legacy `X509 CERTIFICATE` block; use
  standard `CERTIFICATE` PEM blocks.

- UniFi’s daily MongoDB log monitor reports rotation failures to cron and is
  removed when disabled. The managed logrotate policy now uses the same
  configurable threshold as the monitor (500 MiB by default, previously
  100 MiB for the policy) and reports failures to signal MongoDB to reopen its
  log. The monitor also reopens a log MongoDB no longer writes (a stranded
  `mongod.log.1`, found by file identity), fails when that does not work or
  when it cannot inspect mongod's descriptors, and forces rotation only while
  mongod writes the current log. Disabling policy management preserves the
  file.

- Torrent VPN metrics now limit external probes to a quarter of the timer interval
  and publish partial results when slow sources exhaust that budget.

- At boot, hdparm applies settings to available disks immediately. Missing disks
  share one discovery timeout (60 seconds by default).

- GoToSocial rollouts require a direct HTTP 200 from the local readiness endpoint.
  Redirects trigger another attempt while retries remain.

- DNS timer rollouts now bound each status query by the remaining 180-second
  wait budget and distinguish a timeout from an unreadable status or failed job.

- DNS monitoring now rejects truncated or malformed SOA responses, unsuccessful
  queries, answers with more than one SOA record and incomplete SOA records or
  serials outside the unsigned 32-bit range.

- DNS blocklist updates keep the installed list if any configured feed fails
  or yields no usable domains. Activation now waits for Unbound to restart
  with the complete list. An unchanged list leaves an active resolver running.
  Failed activation restores the previous file
  and reports a failed update even when Unbound recovers; a failed publication
  rolls back the same way. Interrupted activation is rolled back before the
  next download. Feed names Unbound cannot load (over 253 characters or a label
  over 63) are skipped.

- voxhelm: `voxhelm_cohere_enabled` (default `false`) installs the `cohere`
  extra, downloads Cohere Transcribe 2 (`mlx-community/cohere-transcribe-2.0-bf16`,
  seven SHA-256-pinned files at a fixed revision, about 4.3 GB) into
  `voxhelm_cohere_model_dir` and renders `VOXHELM_COHERE_MODEL_DIR` and
  `VOXHELM_COHERE_TRANSCRIPT_MODE`, so sync requests with `model=cohere` run
  Cohere in the control service. `voxhelm_dictation_replacements` (default
  `""`) renders voxhelm's dictation replacement rules to
  `<voxhelm_config_dir>/dictation_replacements.txt` and sets
  `VOXHELM_DICTATION_REPLACEMENTS_FILE` and
  `VOXHELM_DICTATION_REPLACEMENTS_SCOPE` (`voxhelm_dictation_replacements_scope`,
  default `dictation`); the rules are validated like voxhelm parses them and
  kept off the host command line. With both off the env file stays
  byte-identical.

- Added rootless regression tests for obs_daily token rotation, mail relay SASL
  credential reconciliation and vibe_coding ownership changes around symlinks.

- OpenClaw canary cleanup now removes only expired attempt files with the
  configured probe ID. Deploying an enabled canary now requires a session ID
  matching `probe-[a-z0-9-]+`. The metrics collector sets JSON file permissions
  before publishing the file.

- OpenClaw calendar time edits preserve the stored title. Calendar listings decode
  iCalendar text escapes in titles and locations.

- The shared-layer size gate lists the five largest file contributions when
  over the cap. Use `uv run --locked python scripts/size_cap.py --files` to see
  the full ranking.

- voxhelm: `voxhelm_parakeet_cli_enabled` (default `false`) installs the
  `parakeet` extra into the root-owned app venv and renders
  `VOXHELM_PARAKEET_BIN` pointing at its `parakeet-mlx` CLI, so sync
  transcription requests with `model=parakeet` and known-speaker jobs run
  Parakeet in the control service. It needs Apple Silicon (the deploy fails
  when the venv has no executable CLI after the sync, which first reinstalls
  `parakeet-mlx` once) and an absolute `voxhelm_parakeet_model_dir`. Off, the
  env file stays byte-identical and no extra is added.

- paperless: the scanner's sshd drop-in appends its former algorithm lists to
  OpenSSH's defaults (`KexAlgorithms +…`, `Ciphers +…`, `MACs +…`, host key
  and public key `+…`) instead of replacing them. The replacing lists applied
  to every login and removed the post-quantum key exchange (sntrup761 on
  macmini's OpenSSH 9.6) and the ETM MACs; the scanner keeps every algorithm
  it had (docs/services/paperless.md).

- `just test-since <base-sha>` selects tests for a committed slice and local
  changes. Deleted paths, including rename sources, select the whole suite.

- Added regression tests for USB backup bookmark pruning, retention,
  snapshot-file attestation and replication health. Monitoring tests exercise
  the rendered storage exporter, Mailgun relay probe, mail metrics and Rspamd
  probe exemption with local fixtures.

- obs_daily: the status endpoint now reports Weeknotes and OpenClaw OpenAI
  login expiry under `logins`. The Studio submits its Weeknotes report, and
  setting `openclaw_state_db` enables an hourly read-only probe that reads
  the database as the numeric owner and group of its directory (no passwd
  entry needed; root-owned directories are refused) and may create SQLite's
  `-wal`/`-shm` files there. Access tokens awaiting refresh count toward the
  password sign-in deadline. Both reports flag logins with fewer than five
  days left and carry only expiry times, never token or login contents
  (docs/services/obs_daily.md, `login-weeknotes`, `login-openclaw`).

- Added offline host-script tests for Tailscale repository key rotation, daemon
  preferences and private-file join failure, and for Sanoid, SMART, ZED and
  Postfix relay configuration and restart handling.

- mailgun_relay: two optional config fields, `rate_limit_token_per_minute`
  and `rate_limit_global_per_minute` (1 to 4294967295), render the Rust
  relay's `MAILGUN_RELAY_RATE_LIMIT_TOKEN_PER_MINUTE` and
  `MAILGUN_RELAY_RATE_LIMIT_GLOBAL_PER_MINUTE`. Unset (the default) renders
  nothing, so the env file stays byte-identical and the limits stay off;
  the values are an owner decision (docs/services/mailgun_relay.md).

- tests: the macOS SSH tunnel's authorization transport is compared with the
  original Ansible SSH arguments frozen as literals; the oracle test no
  longer needs an `ansible` binary and so no longer always skips.

- docs: `docs/base.md` points to `rust/echoport-command-guard/PLAN.md` in
  this repository instead of ops-library.

- voice_session_proxy: the deploy refuses a foreign listener on the
  proxy's port before any change (`port_preflight`), uses `service_rollout`
  (daemon-reload only on a unit change, no restart right after a start) and
  then waits for the port with `wait_port`. A script that fails at start now fails
  the deploy instead of reporting success while the unit sits in its
  `Restart=always` loop. Because such a loop can open the port for a moment,
  the deploy then checks that the unit stays active for 5 s without another
  restart (`NRestarts` unchanged) (docs/services/voice_session_proxy.md,
  "Deploy route"). Operation names change; the files written are unchanged.

- fastdeploy: `secret_key` must be at least 32 characters from
  `A-Z a-z 0-9 . _ ~ + / = -` (base64 and URL-safe tokens); anything else is
  refused before any operation, without printing it. The key is unquoted in
  `.env`, where systemd and the rollout check read whitespace, quotes, `#` and
  `$` differently. FastDeploy refuses to start with a key under 32 bytes
  since its upgrade from `0378583`, so `just pyinfra-check fastdeploy` now
  fails instead of the service after the restart (docs/services/fastdeploy.md,
  "Secrets"). The refusal of multi-line values now names the keys, and the
  FastDeploy smoke deploy uses a key of allowed characters.

- docs: `docs/services/voice_session_proxy.md` documents the voice session
  proxy (running on macmini since `f042f3d`): purpose, configuration
  defaults, the files it writes, unit hardening and the ops-control deploy
  route, including that the deploy does not wait for the port. The new
  `tests/test_docs_coverage.py` fails when a service package has no page in
  the `mkdocs.yml` navigation (packages documented on a shared page are
  listed in its `SHARED_PAGES`, and that page must name them) or when a
  `docs/services/*.md` page is missing from the navigation. The nav drops
  "(in preparation)" and "(prepared)" from Home Assistant, RustFS and
  Paperless, which ops-control deploys. `rust/README.md`'s crate table shows
  the releases and ops-control's pins as of 2026-12-10 (software-live 0.1.3
  on its four hosts; echoport-command-guard 0.3.0, `shadow` on staging and
  `python` elsewhere; metrics-httpd 0.1.2, `rust` only for two staging
  units). README and docs no longer claim a suite under 10 s, that CI runs
  `just check` on every push (the workflows run on manual dispatch only), or
  that ops-deploy holds two toy services and a handful of others.

- mail_backend: `postgres_password` is refused, without printing it, when it
  contains whitespace, `\` or `#` or starts with `'`. `dovecot-sql.conf.ext`
  puts it unquoted into libpq's connect string, where these characters can
  change how libpq or Dovecot's config reader parse the line, and then every
  IMAP and SASL login fails. The rule is deliberately broader than what breaks
  a login (a `#` after a quote or non-ASCII whitespace can still work), so a
  working password can be refused and then needs rotating before the next
  deploy. The refusal applies from the next ops-control pin. New local tests,
  no Docker: the Postfix map and master scripts with a fake `postmap`, the
  Rspamd controller credential script, the relay's HTTP archive transport with
  a fake `curl`, and golden renders of the six Postfix SQL lookups and the
  Dovecot SQL file in both schema modes (`tests/golden/mail_backend`),
  including where each password may appear. The host scripts are unchanged
  (docs/services/mail_backend.md, "Local tests of the mail host scripts").

- rust: `cargo deny --locked check` is green again. The lock moves serde_json
  1.0.154 to 1.0.157 (RUSTSEC-2026-0649, -0650, -0659) and serde, serde_core,
  serde_derive 1.0.229 and pin-project-lite 0.2.17 (yanked) to 1.0.230 and
  0.2.19; the serde_json floors of metrics-httpd and echoport-command-guard
  are 1.0.157, their serde floors 1.0.230. None of the advisories reaches a
  released binary (docs/rust.md, "serde_json features"), so no crate is
  released for it. The guard's `fuzz/Cargo.lock`, stale since H1, is
  regenerated; `just rust-check` now checks that it resolves with `--locked`
  and passes cargo-deny (`deny.toml` allows NCSA for `libfuzzer-sys` only),
  and runs `METRICS_HTTPD_STANDALONE=1 cargo test -p metrics-httpd` alone as
  well, since the workspace run unifies software-live's `raw_value` into it;
  a new test checks there that `$serde_json::private::RawValue` stays an
  ordinary key, as in Python.

- traefik_deploy: the default release is 3.8.1 (from 3.8.0; under the owner's
  standing approval for the 3.8 line). It fixes GHSA-h422-c34x-hh7w,
  GHSA-mr26-95m4-7g93 and GHSA-wggr-xpvg-397w (all high, `<= 3.8.0`).
  Archive digests checked against the release's checksums file and the GitHub
  asset digests (amd64 `555c2074…`, arm64 `5415b70f…`). heis and verfuerth
  take it with their ordinary deploy and their `*_traefik_checksum`; the smoke
  VM provisions 3.8.1. No 3.8.1 migration item applies to the configurations
  here (review in ops-control's `docs/TRAEFIK_UPDATES.md`).

- snappymail 3.3.1 (from 3.2.1; signed archive verified with the release
  key): security fixes for the image proxy's SSRF guard, which checked only A
  records and let internal AAAA addresses through (GHSA-c7cr-pr8h-mpp5), an
  SSRF in plain-to-HTML message conversion and an XSS in mail addresses, plus
  the 3.3.0 features and fixes (mark-as-read button, RFC 8058 one-click
  unsubscribe, the Quokka theme, folder ACL and plugin hook fixes). A new
  `_mail_web/releases` manifest built like the earlier ones (the builder
  reproduces the 3.2.1 manifest byte for byte); 3.2.1 becomes `previous_only`
  for the in-place update, 3.3.0 gets no manifest. 3.3.1 adds or removes no
  `application.ini` keys (`RainLoop/Config`, the domain model and `setup.php`
  are unchanged), keeps the PHP 8.2 minimum and needs no new PHP extension.
  GHSA-m3v9-gh63-3jc8 (shared settings storage of independent IMAP accounts)
  names 3.3.2 as its fix, which is not released yet.

- fastdeploy: the production venv is synced with `uv sync --frozen --no-dev`,
  so the dev group (jupyterlab, notebook, nbconvert, ansible-core, pytest,
  mkdocs, ...) no longer lands in it. A `uv sync --check` while planning
  (changes no package; uv may write `.venv/.lock` and its cache) also
  triggers the sync when the source is unchanged, so the first deploy after
  this change removes the dev packages from an existing venv. The unit gains
  hardening that leaves the sudo-run runners working: `PrivateDevices`,
  `ProtectKernelModules`, `ProtectKernelLogs`, `ProtectKernelTunables`,
  `ProtectControlGroups`, `ProtectHostname`, `LockPersonality`,
  `RestrictRealtime` and `RestrictAddressFamilies=AF_UNIX AF_INET AF_INET6
  AF_NETLINK` (no `ProtectSystem`/`ProtectHome`: root runners restore across
  the file system). The unit file changes, so the deploy reloads systemd and
  restarts FastDeploy as on every deploy. Deploy `fastdeploy` to apply. The
  previous pin restores the former unit, but with an unchanged source it does
  not reinstall the dev group (nothing at runtime needs it); to get it back,
  run `uv sync --frozen` as `fastdeploy` in the site directory with
  `UV_PROJECT_ENVIRONMENT=<site>/.venv`. See [Unit hardening](services/fastdeploy.md#unit-hardening).

- systemd_unit_masks: `root_excluded_user_units` keeps user units out of
  root's user manager with a `ConditionUser=!root` drop-in under
  `/etc/systemd/user/<unit>.d/`; other accounts start them unchanged, and an
  entry dropped from the list has its drop-in removed. For PipeWire's
  `wireplumber.service` and `filter-chain.service`, which logged
  `Dependency failed` on every root SSH login. Deploy `unit_masks` to apply.
  See [User units root's user manager must not start](base.md#user-units-roots-user-manager-must-not-start).

- voxhelm: `voxhelm_wyoming_max_connections`, `voxhelm_wyoming_max_inference_threads`,
  `voxhelm_wyoming_max_event_data_bytes` and `voxhelm_wyoming_max_event_payload_bytes`
  render the Wyoming sidecar's connection, inference and per-event limits into
  `voxhelm.env`. All default to `""`, which leaves the variable out (app default; an
  empty payload limit stays derived from the audio cap), so the default `voxhelm.env`
  is unchanged. A set value, and now also `voxhelm_wyoming_stt_max_audio_seconds`,
  must be a positive integer: `0` and negatives fail validation before connection
  instead of stopping the sidecar at start (`0` for the audio cap was accepted
  before). Breaking for the audio cap: strings, booleans and floats such as `"8"`,
  `true` or `8.0`, which the role used to coerce into a valid setting, are now
  rejected; write a plain integer. A changed limit restarts the enabled units like
  any `voxhelm.env` change (with the default launchd state management). See [Wyoming limits](services/voxhelm.md#wyoming-limits).

- mail_backend: OpenDKIM also signs `List-Unsubscribe-Post`. `SignHeaders`
  is libopendkim's default list plus that field, so a newsletter's
  `List-Unsubscribe` and `List-Unsubscribe-Post` are both covered by the
  signature (RFC 8058 section 4). Ordinary mail keeps the same signed fields;
  `OversignHeaders` stays `From`. Verified with a throwaway key against
  OpenDKIM 2.11.0~beta2 in an owned Docker fixture. Deploy `mail_backend` to
  apply (OpenDKIM restarts). See [DKIM signed header fields](services/mail_backend.md#dkim-signed-header-fields).

- Mailgun relay ingress accepts `ingress_allowed_ip_ranges` to restrict both Traefik routers to the listed source networks.

- Vector APT installs the December 2026 signing key alongside the existing
  Datadog keyring before refreshing the configured repository. Roll out the
  updated role on hosts using this source to restore signed index updates.
  See [Vector APT installation](infra.md#vector_apt_install).

- FastDeploy skips the checkout's top-level `notebooks/` and backend `tests/`
  on source sync. Frontend tests still ship for the type check. Previously
  shipped copies require separate review. See [Source sync](services/fastdeploy.md#source-sync-source_excludes).

- django_site: `route.auth` (`RouteAuth(internal_ip_ranges)`) puts a Wagtail
  route behind the dual router: no Basic Auth from the internal ranges
  (priority 120, canonical CIDRs), Basic Auth from the secrets
  `basic_auth_user` and `basic_auth_password` for everyone else (priority
  100). `public_reason` is now required only without `auth`. `restore_scrub`
  (`RestoreScrub(sql)`, PostgreSQL sites) installs the oneshot
  `<unit>-restore-scrub.service`, which runs fixed SQL through
  `manage.py dbshell` as the site's own database role in one transaction (a guard in that
  session refuses another endpoint, database or role and a superuser); the web and worker units require
  it, so every start of the site scrubs first and a failed scrub keeps it
  down. See [Basic Auth on a Wagtail route](services/django_site.md#basic-auth-on-a-wagtail-route)
  and [Restore scrub](services/django_site.md#restore-scrub).
- Echoport homepage and python-podcast production-DB runners: with
  `<prefix>_restore_scrub_unit` set, the staging restore starts that unit
  after `pg_restore` and before the site (step `scrub_restored_data`); a
  failed scrub fails the restore, and a restore that fails from the drop
  attempt on leaves the site stopped. Empty (default): unchanged. Re-register the
  runners after the destination's guard policy lists the unit. See
  [Staging restore scrub](services/echoport_runner.md#staging-restore-scrub).

- echoport runner known hosts (`access.known_hosts_entries`): a pinned
  ed25519 host key no longer replaces another ed25519 key of the same name in
  `known_hosts`. When the file's `ssh-keygen -F` answer (plain or hashed
  entries) holds a different ed25519 key, the registration refuses before
  writing anything; before, the pin overwrote it in place. Scanned keys
  (no pin) behave as before. Other key types and `@revoked`/`@cert-authority`
  lines are left alone. A failed `ssh-keygen -F` now refuses instead of
  reading as "no entry", and a known-host name must be lowercase. See
  [Known host](services/echoport_runner.md#known-host-accessknown_host).

- rustfs replication monitor (`replication_monitor.py`, the source's
  heartbeat writer and the replica's probe): one monotonic budget per run
  (600 s) bounds every request attempt (at most 30 s of wall clock, never
  more than is left) and every retry pause (checked before the pause). A
  request lost in transport is retried after 3 and 10 s; a complete HTTP
  answer is not. The SigV4 helper (`iam_host.py`) now treats a body cut
  short of its `Content-Length` as lost instead of returning it. Each
  heartbeat PUT is sent once and, when its answer is lost, read back by the
  run's new `run_id` (confirmed, or the job fails as unconfirmed), so a run
  adds at most one version of each heartbeat object. Listings, queue
  counters and heartbeat fields are validated, and every failure names side,
  operation and listing page, malformed answers included (`replica list
  backups page 37: ...`); the probe's `status.json` `error` gets the same
  prefix. Between 2026-12-01 and 12-07 single lost requests
  among the several hundred of a heartbeat failed the fractal unit about ten
  times. Takes effect with the `rustfs` deploy of the source and the
  replica (script only, no restart). docs/services/rustfs.md.

- Marina-template live restores check the backup image before stopping the
  service and let SQLite recover any old rollback journal or WAL against its
  own database. The runner installs the verified image by atomic rename only
  when the old sidecars are absent and holds the service stopped if the
  database generation is uncertain. Apply the exact destination guard
  policy before re-registering the runner. See
  [Live SQLite restore](services/echoport_runner.md#live-sqlite-restore-in-the-marina-template).

- bounded-httpd (every Python HTTP endpoint, `static_site` included): the
  listen backlog is set explicitly to `BOUNDED_HTTPD_LISTEN_BACKLOG` (128, as
  in the Rust `metrics-httpd`) instead of socketserver's
  `request_queue_size` default (5 on the hosts' Python, observed on staging
  with `ss -ltn`). On staging the
  static sites `benchmarks-static` (127.0.0.1:10061) and `nina-portfolio`
  (127.0.0.1:10071) logged listen-queue overflows ("Possible SYN flooding",
  `TcpExtListenOverflows`) when a crawler burst of several hundred requests a
  second arrived through Traefik. Takes effect with each service's next
  deploy, which rewrites the script and restarts the unit.

- dns (`ddns_update.py`): a run that wrote its status file exits 0 even when
  it failed (`run_ok=False`); its errors reach Nyxmon through the status
  endpoint (`summary.consecutive_failures`, critical at 15). On the night of
  2026-12-08 ns1 timed out for about 40 minutes during a WAN reconnect; the
  unit failed five times in an hour and paged through obs_daily's "Systemd
  restart loops" although the DDNS check stayed within its tolerance. An
  unexpected exception or an unwritable status file still fails the unit.
  Takes effect with the `dns` deploy (same pattern as the rustfs probe,
  2026-11-20).

- `marina_staging_backup.py.j2` (marina-staging, marina-production,
  durchreiche-production): a backup also copies a hot rollback journal
  (`<db>-journal`, left by a writer that died mid-transaction), so the local
  `sqlite3 .backup` rolls the cut-off transaction back instead of archiving
  its pages. The `scp -f` of the journal is also the existence check (the
  pinned guard already allows it; `test -e` cannot tell a missing file from a
  failed lookup): only exit 1 with scp's own `scp: <db>-journal: No such file
  or directory` as the one stderr line (OpenSSH `** ` warnings aside) means
  absent. A guard refusal or policy error, any other lookup error, a lost
  connection or a journal that does not arrive fails the run. Takes effect
  when a runner is registered again. The template is in `render.FORKED` now.
  docs/services/echoport_runner.md.

- logyard vector: the Loki sinks no longer set
  `dangerously_allow_unconfined_template_resolution`, so Vector no longer
  logs its SECURITY warning at every start. Vector 0.58 and newer accept the
  templated `service` and `level` label values without it; a host that runs
  Vector 0.57 (the one release that refuses them) stops the deploy before
  any change, and `allow_unconfined_label_templates` and
  `supports_template_confinement` are gone (passing them is refused). The
  labels stay the fixed five (`host`, `source_type`, `environment`,
  `service`, `level`), now bounded by the remap: `level` is one of the eight
  names, and `service` loses a trailing `-<uuid>`/`@<uuid>` (transient units
  such as `traefik-tx-<uuid>`, which created a stream per Traefik
  transaction) and becomes `journald` when it is longer than 64 characters
  or holds other characters than letters, digits and `@._:+()/\-` (a
  caller-chosen `SYSLOG_IDENTIFIER`). Of the 287 `service` values Loki held
  over 30 days only those eleven UUID-suffixed ones change. The
  level of zap's console lines (`<time>\t<level>\t...`, InfluxDB 2's startup
  lines on stderr) is now read from the line, so they no longer arrive as
  `error`. The level table is defined only in the file parsers that use it
  (VRL warned `unused variable names` for `traefik` and `postgres` at every
  start). New file `kind` `nginx` for nginx's error log: the level from its
  `[level]` tag, the trailing `referrer` field never shipped, and everything
  from the first `?` to the end of the line becomes `?REDACTED` (nginx does
  not escape quotes or `<` in query values; a line with a query loses its
  `upstream` and `host` fields with it). `min_levels` matches the bounded
  `service` and, failing that, the name before the bound. On Linux the
  version gate and both validations run `/usr/bin/vector`, the binary
  `vector.service` starts; on Darwin all three run the configured
  `binary_path` (default `/opt/homebrew/bin/vector`).

- obs_daily: swap levels (`host.memory_swap_free_bytes`, `_used_bytes`,
  `_total_bytes`) are no longer metric deviations; a full swap of cold pages
  costs nothing (macmini, obs-2026-11-27-1) and macOS sizes its swap files with
  use. The pack judges swap by the swap-in rate instead:
  `host.memory_swapped_in_bytes_per_second`, derived per host from hourly
  maxima of `host.memory_swapped_in_bytes_total`, as the day's mean and its
  busiest hour against the host's own 14 days. Only a rise at or above the new
  `swap_in_floor_bytes_per_second` (262,144 B/s, 64 pages a second) is
  reported; counter gaps over 90 minutes are left out. The rate is formed only
  for the hosts in the new `swap_in_hosts` (default none: no swap-in check).
  List Linux hosts only: there Vector reads the counter from `pswpin`, on macOS
  it counts Mach page-ins including file-backed paging. The next deploy
  rewrites the pack script and its config.
- logyard vector: traefik file sources take `websocket_routes` (`{router,
  path}`, default none). On those endpoints an HTTP/1.1 `GET` with status 0
  (Traefik's log line for a closed WebSocket) ships at level `info` instead of
  `error`; status 0 on any other router, path, method or protocol, and a
  missing or unreadable status, stays an error. With routes, the common log
  format's literal status `0` parses (it was an unparsed line before), a
  status that is no JSON integer or no number from 100 to 599 (`true`, `0.0`,
  `1`, `n/a`; in the common log format only three digits, so `+200` and `0200`
  too) counts as 0, an error that is always shipped, and a
  `min_level` above `info` is refused (it would drop those lines). Without routes the rendered fragment is unchanged (obs-2026-11-29-1:
  an open OpenClaw tab produced about 2,900 error lines a day).
- mail_spam: `neural_enabled` (default unset: `local.d/neural.conf` is left
  alone) writes `local.d/neural.conf` with `enabled = false;` or `true`. A
  `neural.conf` the role did not write (no `# Managed by ops-deploy: mail_spam
  neural_enabled` line, exactly) stops the deploy instead of being replaced.
  Known, accepted limits: the check runs at plan time (a file created before
  the write is replaced) and reads through a symlink or FIFO at that path.
  macmini
  sets `false`: with the default training thresholds a low-volume host never
  trains a network, so the module contributed nothing and logged about 750
  warnings a day (obs-2026-11-27-4). Its Redis keys stay. The first deploy with
  the setting writes the file and restarts Rspamd once.

- tailscale metrics: optional mdraid scrub consistency
  (`require_mdraid_consistent`, per-array `mdraid_mismatch_max`) and SATA
  SMART health (`ata_devices` with per-disk `max_reallocated` /
  `max_reported_uncorrect` baselines, `require_ata_healthy`). Each array
  reports `mismatch_cnt`, `sync_action` and `last_sync_action`; the Nyxmon
  target gets one warning rule each (`$.summary.mdraid_consistent`,
  `$.summary.ata_healthy`). Off by default; the NVMe reads now share one
  `read_smart` helper with the ATA reads (same scopes, deadline and kill
  policy, unchanged unit names).

- homeassistant: the pinned GPS Timeline 0.1.0-beta.3 is installed with a
  local fix (`GPS_TIMELINE_PATCHES`, keyed by the archive's sha256): entries
  with an unset places/activity entity no longer make every entity registry
  update raise `AttributeError` (`None.lower()`). The install stamp gains
  ` patch:<digest>`, so the next deploy reinstalls the component and restarts
  Home Assistant once. A patch that no longer matches fails the deploy and
  keeps the installed component.

- snappymail 3.2.1 (from 3.2.0; signed archive verified with the release
  key): upstream bug fixes (IMAP connection errors no longer reported as
  authentication failures, OpenPGP.js key persistence, decryption and
  signature verification, deleting a selected but unchecked message, Unicode
  search, guarded `array_any()` polyfill). A new `_mail_web/releases` manifest
  built like the earlier ones (the builder reproduces the 3.2.0 manifest byte
  for byte); 3.2.0 becomes `previous_only` for the in-place update; 3.2.1 adds
  or removes no `application.ini` keys and keeps the PHP 8.2 minimum.

- nyxmon: optional `retired_units` and `retired_route_files` (default none)
  for taking over an earlier, unmanaged install on the same host, such as
  staging's Ansible-era nyxmon 0.1.3. The units are stopped, disabled and
  their unit files removed before any other step (two agents never write one
  database); the route files are removed right after the managed route is
  written. Without them nothing changes for existing hosts.
- nyxmon_site_checks: `ping` is an accepted `check_type` (the Rust agent
  0.1.8 runs ping checks); its `url` is a host name or IPv4 address,
  validated like a `tcp` check's.
- nyxmon_site_checks: `dns` is an accepted `check_type`. Its `url` is the
  record name to query; unlike a host name it may hold `_` labels
  (`_dmarc`, `mail._domainkey`). Other types and the validation of the
  existing ones are unchanged.
- mail_backend: `main.cf` sets `disable_vrfy_command = yes`, so Postfix
  answers `VRFY` with 502 instead of confirming addresses. No client uses
  `VRFY`; the next deploy rewrites `main.cf` and restarts Postfix once.

- tailscale metrics: optional `watched_peers` (default none). The collector
  also reports the node-key expiry of those tailnet devices from its own
  netmap (`tailscale.peers_by_name.<name>`), warning at `peer_warning_days`
  (21) and critical at `peer_critical_days` (3); a `TailscaleNyxmonTarget`
  with the same names gets a critical and a warning rule per peer. The
  devices that actually expire (macOS clients such as studio and atlas) run
  no collector, and the four Linux hosts that do have key expiry disabled, so
  the existing checks could never fire. Without peers the exporter's payload
  only gains an empty `peers_by_name` and two `true` summary booleans; the
  rendered exporter changes (golden updated), so the next deploy rewrites it
  and refreshes the cache once.
- fractal_monitoring: optional `usb_rotation_device_names` (default none).
  The backup report gains `usb_replication.rotation` and
  `usb_replication.rotation_fresh`, false when any named rotation drive last
  succeeded longer than `usb_protection_max_age_hours` ago. Before, only the
  newest success counted: on 2026-12-02 drive `stkt39te` had last succeeded
  on 2026-10-17 without any alert. `usb_replication.ok` is unchanged. The
  backup exporter changes (golden updated); `backup_metrics_usb_health.py`
  gains `build_usb_rotation_health`.

- backup source: the mail stage script (`mail-backup-stage.sh` on the mail
  host) keeps its output root-only. It runs with `umask 077`, sets the stage
  directory to `0700` (it already exists on the live host, so the umask alone
  would not change it) and each of `database.dump`, `config.tar.gz` and
  `manifest.yml` to `0600` before moving it into place (a leftover `.tmp`
  file from a failed run would otherwise keep its old mode). Until now they
  were `0755`/`0644`, readable by every local account although they hold the
  DKIM private keys, the relay password, the mail SQL configs and the mailbox
  password hashes. Fractal pulls them as root over the forced-command key, so
  the pull is unchanged; the existing files get their new modes on the next
  stage run.

- `just test` caps its default pytest-xdist worker count at 4: still half the
  CPUs (at least one), but never more than 4, the most the shared machines
  allow per suite. `PYTEST_JOBS` still overrides it (a number, or `auto`).
  `docs/development.md` follows.

- static_site: two options for a static website published from its own git
  repository: `excludes` (extra rsync exclude patterns, for example a
  repository's `*.md` and dotfiles; `.git` and `.ops-deploy-*` stay excluded
  anyway) and `traefik_aliases` (more names on both routers; HTTPS requests
  for them redirect permanently to `traefik_host` with path and query kept).
  Aliases are lower case and distinct from `traefik_host` in any case; the
  redirect matches only an alias as the whole authority (any case, optional
  trailing dot, optional and possibly empty port, a path or a query without
  a path). Both default to off: the unit, server script and route of
  existing sites (benchmarks_static) render byte for byte as before (goldens
  unchanged, new `aliases` golden).

- base.tlshd: the trust drop-in binds the directory `/etc/tlshd/trust`
  (holding only `ca-certificates.crt`, the private CA) over `/etc/ssl/certs`
  instead of the CA file over the bundle file. On 2026-12-01 unattended
  `ca-certificates` 20261130 renamed a new bundle into place, which detached
  the file bind in tlshd's namespace: tlshd saw the 112 public certificates,
  every NFS handshake failed and the macmini media mount returned `EACCES`
  for about five hours. The directory is never replaced. The next deploy
  writes `/etc/tlshd/trust/ca-certificates.crt`, replaces the drop-in, reloads
  systemd and restarts tlshd once; the deploy's trust check now reads the
  bundle through `/proc/<MainPID>/root` (no `nsenter`) and requires tlshd's
  `/etc/ssl/certs` to be `/etc/tlshd/trust` (device and inode). A
  planning-time probe reloads systemd and restarts tlshd also when the files
  already match but the running tlshd lacks the directory bind (a run that
  died between the drop-in and the reload or restart).
- nfs_tls_status: optional `tlshd_ca`. With it, the report has a
  `tlshd_trust` entry (`ok` when the running tlshd's `/etc/ssl/certs` is
  `/etc/tlshd/trust` by device and inode and its bundle is exactly that CA
  file) and the Nyxmon check a critical `$.tlshd_trust.ok`
  rule in `check_conditions()`. A Nyxmon check whose `data.checks` are a
  hand-written list instead of `check_conditions()` gets no new rule: add
  `{"path": "$.tlshd_trust.ok", "op": "==", "value": true, "severity":
  "critical"}` and redeploy the check. The existing checks stayed green during
  the outage above.

- homeassistant: Location Timeline Card 2.0.5 (from 1.9.3; `timeline_card.js`
  sha256 `e955e967…7ab0`, matches the release asset's digest). 2.0 needs Home
  Assistant 2026.10 or newer and moved per-entity options into `entities`; a
  card with `entity: <one id>` no longer loads, so the dashboard card and the
  resource's `?v=` are changed in the UI after the deploy
  (docs/services/homeassistant.md).

- logyard_vector: the best-effort redaction also hides Matter setup codes:
  the digits after `pincode`, `passcode`, `setup (pin) code` or `pairing
  code` (python-matter-server logged `Open Commissioning Window complete
  setting nodeid <n> pincode to <code>` in clear text into the journal and
  Loki, 2026-11-29) and `MT:` QR-code payloads. The next `logyard_vector`
  deploy rewrites the fragment and restarts Vector.

- snappymail 3.2.0 (from 3.1.4; signed archive verified with the release
  key): fixes GHSA-q76m-wrw4-pc7q (high: stored XSS via IMAP folder name,
  GnuPG option injection, SSRF bypass), GHSA-9cg5-w57w-g5f8 and
  GHSA-fxmr-mpr7-79vr (IMAP/Sieve/SMTP command injection) and
  GHSA-9cmw-3ghj-9q55 (log path). A new `_mail_web/releases` manifest built
  like the earlier ones (the builder reproduces the 3.1.4 manifest byte for
  byte); 3.1.4 becomes `previous_only` for the in-place update; 3.2.0 adds or
  removes no `application.ini` keys.

- daybook_sessions now binds `json_budget` in the Weeknotes identity/policy
  closure. Daybook's `cast_client` has imported it since 2026-11-25. Without
  it, every Studio sessions deployment with the reconciler enabled failed
  with `sessions_public_repository_policy_invalid`.

- Toolchain pins (2026-11-30): uv 0.13.10 for the deployment selections
  (`UvInstallConfig` default, `HomeAssistantUvConfig`, `PaperlessUvConfig`,
  MeTube's explicit selection; was 0.13.9; the smoke fixtures keep their own
  versions) for GHSA-vjvj-3m3f-fgmm (low: ZIP members
  whose descriptor size disagrees with the central directory, uv <= 0.13.9).
  Checksums from the release's `.sha256` files, equal to the GitHub asset
  digests.

- obs_daily: `logs.volume` also leaves out the `service="session"` and
  `service="run"` streams, the labels Vector now gives every login session and
  transient unit. Their `session-<n>.scope` units, grouped by unit, broke Loki's
  limit of 500 series, and the section failed in every pack from 2026-11-26.

- base.interface_name_pins (new): pins network interface names to permanent
  MAC addresses with `/etc/systemd/network/*.link` files and runs
  `update-initramfs -u -k all` only when a file changed, so the initramfs udev
  hook carries the pins too. Refuses a pin whose MAC no interface has; never
  renames a running interface ([base deploys](base.md#interface_name_pins)).

- voxhelm: `voxhelm_wyoming_tts_default_voice` (default `""`) renders
  `VOXHELM_WYOMING_TTS_DEFAULT_VOICE`, the voice for Wyoming TTS requests that
  name none (Home Assistant sends none for a TTS URL without `voice=`).

- openclaw: `openclaw_gateway_node_commands_allow` (default `[]`) sets
  `gateway.nodes.commands.allow`, for opting in to node commands such as
  `reminders.add` on the iOS app.

- openclaw: with the Traefik route enabled, the gateway config also sets
  `gateway.publicOrigin` to `https://<openclaw_traefik_host>`, so the Control UI
  can create mobile setup codes (**Connect a device**) and `openclaw qr` works.
  Before this, a gateway bound to loopback refused both.

- docs: describe the current pyinfra deployment and lifecycle commands, remove
  retired Ansible rollback and coexistence instructions, and mark migration
  plans and role comparisons as historical.

- minecraft_java: `control_user` grants a local account permission to submit
  start and stop jobs for the configured unit through polkit JavaScript rules.
  Freeze and thaw fall through to the host's other polkit policy. Clearing the
  setting schedules rule removal first, before the loader/world guard and UFW
  check. Removing the service also deletes the rule. The
  [Minecraft deploy docs](services/minecraft_java.md) cover manual revocation
  when planning aborts, prerequisites, and the accepted systemd job-mode risk.

- livekit: `turn_domain` switches on LiveKit's embedded TURN server over
  TLS on 443: `livekit.yaml` gains `turn` (`external_tls`, no UDP TURN,
  relays allowed to `node_ip` only, every other peer denied, PROXY protocol
  from loopback) and the route file a TCP router `livekit-turn`
  (`HostSNI(<turn_domain>)`, TLS terminated by Traefik) to
  `127.0.0.1:<turn_tls_port>` (default 5349) with a PROXY v2 header. Needs
  livekit-server v1.13.10 or newer: with `turn_domain` the config refuses a
  `server_image` without a `vX.Y.Z` tag at v1.13.10 or above. With it the
  deploy also reserves the media range (`net.ipv4.ip_local_reserved_ports`,
  written to `/etc/sysctl.d/60-livekit-reserved-ports.conf` and applied with
  `sysctl -w`), after refusing when another value is reserved or another
  program listens on a UDP or TCP port in the range, so no other
  program's socket can land on a port a relay may reach. Without it both
  files are unchanged and nothing is reserved.

- openclaw: every deploy installs `openclaw-gateway-weekly-restart.timer`
  and its oneshot service, which run `systemctl try-restart` of the gateway
  every Sunday at 04:00 (host time, fixed; a stopped gateway stays stopped).
  A workaround for upstream openclaw#181687, whose prepared-model-catalog
  worker grows by about 0.26 GiB a day until the gateway restarts. The
  removal removes both units.

- base: new pyinfra-only `cpu_tcc_offset` (`CpuTccOffsetConfig(offset=…)`).
  It writes one managed udev rule, `/etc/udev/rules.d/60-cpu-tcc-offset.rules`,
  that sets the CPU's TCC offset through the `intel_tcc_cooling` cooling
  device at every boot, so the processor throttles itself `offset` °C below
  TjMax; when the rule changed, or the device holds another offset, the
  deploy replays that device's udev event and fails unless `cur_state` then
  reads back as the offset. The rule is renamed into place from a temporary
  file next to it, so a symlink at the rule path is replaced, never written
  through; an unreadable `cur_state` fails the deploy (only a host without the
  device skips the apply). For macmini (i5-8500B, TjMax
  100 °C), which reached 100 °C in short turbo bursts.

- recorder: `guest_basic_auth` splits the route: clients in
  `internal_ip_ranges` reach everything without auth, everyone else only the
  guest paths (recording pages, their assets, join, chunk upload) behind basic
  auth; the host dashboard and its API get no router for them.
  `external_guests=False` drops the external routers again and keeps the
  internal ones. `livekit_signal_port` serves LiveKit's `/rtc` on the recorder
  host (in every mode, also as one public router without `guest_basic_auth`)
  so the signalling WebSocket is same-origin; `livekit_url` overrides the
  secrets' value and must then be the recorder's own `wss://` URL. With none
  of these set the route is unchanged. The env-file quoting check applies to
  the values written, no longer to every key of the secrets.
- livekit: `traefik_internal_ip_ranges` restricts the HTTP route to those
  clients (default: unchanged).

- rust: metrics-httpd and software-live use `jiff` instead of the
  unmaintained `chrono` (RUSTSEC-2026-0543); `rust/deny.toml` no longer
  ignores the advisory. Released binaries are unchanged until their next
  release. The output stays byte for byte the same (meta `generated_at`, the
  access-log time, lifecycle dates, `patch_window_ends_at`; compared with
  chrono over two million instants of the years 1 to 9999), with two
  deliberate edge changes in software-live (README "Traefik patch window"):
  a `published_at` with a leap second (`:60`) or a signed year (`-0001-…`,
  `+10000-…`) no longer counts as GitHub's form, and a Traefik patch window
  that would end after 9999-12-31T23:59:59Z reports
  `outdated_running_version` instead of a `+10000-…` end. A `now` outside
  the years 1 to 9999 fails as CPython on Linux does: a `ValueError` that
  names the year (chrono named it only up to ±262143); a `now` that fits
  the 64-bit `time_t` but not the years glibc's `gmtime` can hold (year -
  1900 outside a 32-bit `int`, about ±2.1 billion) gives an `OSError`
  (EOVERFLOW) instead of chrono's `ValueError`, and one beyond `time_t`
  still gives `OverflowError`.

- rustfs: the replica probe gives an object or size delta the same grace as
  a non-empty replication queue: `ok` (cause in `warning_reasons`) below
  `queue_warning_minutes`, `warning` until `parity_critical_hours`, then
  `critical`. On 2026-11-25 and 26 the `backups` heartbeat at 03:00 CET
  caught a backup object between the source and the replica listing (1.2 GB
  over the 1 GiB tolerance, empty queue), which paged the Nyxmon check
  "RustFS Replica macmini (JSON Metrics)" for 15 minutes. A persistent gap
  is still critical after an hour, and the status endpoint is unchanged.

- homelab: the default-services probe runs `add_default_services` in
  autocommit, without its outer `transaction.atomic()`. Since homelab
  `96f7f4e` the command refuses to run inside a transaction, so the probe
  failed and every homelab deploy stopped at "Probe again: homelab default
  services". Writes are still refused before they reach the database or the
  logo storage.

- voxhelm: `voxhelm_wyoming_stt_backend: parakeet-mlx` selects the resident
  Parakeet backend for Home Assistant voice; it adds the `parakeet` uv extra
  and needs the new `voxhelm_parakeet_model_dir` (rendered as
  `VOXHELM_PARAKEET_MODEL_DIR`, absent while empty).
  The runtime probe now also judges extra requirements that carry a
  platform marker (with `packaging` from the venv), so a selected `parakeet`
  extra that is missing triggers the `uv sync`; before, such requirements
  were skipped and the first deploy left the extra uninstalled.

- voxhelm: the Wyoming sidecar plist gets `ProcessType=Interactive`
  (`voxhelm_wyoming_stt_process_type`, `""` restores the launchd default),
  and `voxhelm_wyoming_stt_warmup` (default true) renders
  `VOXHELM_WYOMING_STT_WARMUP` so the sidecar loads its STT model at start.
  The launchd default throttled voice STT to 1.2-2.6 s per turn on a busy
  Studio (0.45 s unthrottled), and the first command after each restart took
  about 12 s for the lazy model load.
  The launchd converge now waits up to 60 s for a booted-out unit to unload
  before bootstrapping it again: the first deploy with the changed plist
  left the Wyoming sidecar unloaded because `bootstrap` raced the exiting
  process (fixed by hand on 2026-11-25, then by this wait).

- openclaw: optional `openclaw_weeknotes_reminder_deliver_to` (Telegram chat
  id). When it is set, the weekday `weeknotes-reminder` job runs the weeknotes
  handler's `reminder` command as a command payload, with no model call, and
  announces its output to that chat. It stays silent (`NO_REPLY`) when there
  is nothing open or the day is snoozed. Empty (the default) keeps the
  main-session system event. There the agent decided on its own and the
  reminder stayed `mute` every day in `message_tool_only` delivery mode. The
  `cron` step replaces the old form of the job.

- tailscale metrics: optional NVMe health in the cached endpoint
  (`nvme_devices`, `require_nvme_healthy`). The root collector reads each
  listed controller's (at most eight) SMART/health log with `smartctl -j`, in
  parallel under one 25 s deadline and each in its own transient
  `systemd-run --scope` named per disk, so a hung reader is killed once, never
  waited for, never holds the collector unit and is never joined by a second
  one (the deploy installs `smartmontools`), and
  reports Critical Warning, temperature, spare, wear,
  media and error-log counts per disk (`storage.nvme_by_name`) and
  `summary.nvme_healthy`; when required, `overall_ok` and the Nyxmon check
  (a critical rule after the mdraid one) include it. Without devices the
  output only gains `null`/empty NVMe fields; the collector script changes
  on every host, which refreshes the cache once on its next deploy.

- homeassistant: optional pinned ApexCharts card (`apexcharts_card`,
  `RomRider/apexcharts-card` v2.2.3, sha256-checked) installed as
  `config/www/apexcharts-card.js` like the Location Timeline Card; off by
  default, Home Assistant restarts only when the file changed.

- rust/metrics-httpd: the parity harness compares the port with the endpoint
  scripts ops-deploy installs today (`src/ops_deploy/...`) instead of the
  copies frozen with the move from ops-library; those copies are removed from
  `rust/oracle` (the role defaults stay). The torrent-vpn script comes from
  ops-deploy too, so the harness needs no ops-control checkout and no longer
  skips that variant. A change to an installed endpoint that alters what the
  fixtures record now fails `just rust-check` until the
  fixtures are regenerated, and then until the port agrees wherever the
  replay and the parity harness compare. Found by the switch and fixed in the
  crate and released as `metrics-httpd-v0.1.2` (from `98473ac2`; README
  release table): `script` mode still put a failing
  metrics script's stderr into the 502 page, which the Python endpoint stopped
  doing because it can name internal paths. It now answers the fixed "Metrics
  script failed" and logs the stderr. Three script cases that used to be
  allowed differences (multi-line, long and non-latin-1 stderr) are plain
  parity cases, and the slow-client check expects no stall on either side
  (the installed Python endpoints are threaded).

- chesslab: first conversion of
  [root writes in service homes](plans/root-writes-in-service-homes.md). The
  source sync runs as the service user (no `--chown`), `site` and `data` are
  created by the service user after a read-only check of the path to the
  home, every command in the site (and the Echoport/Nyxmon wiring commands in
  theirs) enters its directory as the service user, the user query runs as the
  service user with `-init /dev/null`, the migration check opens the database
  read-only (`mode=ro`), and the users stamp is read without following a link
  or blocking. A probe that fails now stops the deploy while it plans instead
  of scheduling the step it gates ("Probe again" operations are gone). New
  `verify_only` setting: only read-only operations plus the convergence
  predicates, for the first stage of the rollout. On a converged host a deploy
  changes nothing and restarts nothing; a `site` or `data` that is a symlink
  or not the service's now fails the deploy. Not rolled out: the rollout is
  the class-B plan in that document.
  - New `ops_deploy.services._service_home` (`as_user`, `trusted_home_check`,
    `user_directories`, `sync_tree_as_user`, `uv_sync_as_user`), documented
    under "Deploy helpers". It lives with the services because the shared
    layer is at its size cap; `sync_tree`, `system_user` and `uv_sync` are
    unchanged, and so is every other service.

- traefik_deploy: the default release is 3.8.0 (from 3.7.19; owner decision
  2026-11-24 for the 3.8 line). Archive digests checked against the release's
  checksums file and the GitHub asset digests (amd64 `266f4b02…`, arm64
  `3c85f6f4…`). heis takes it with its ordinary deploy and
  `heis_traefik_checksum`; the smoke VM provisions 3.8.0. No 3.8.0 migration
  item applies to the configurations here (review in ops-control's
  `docs/TRAEFIK_UPDATES.md`).

- postgres_install: refuses before any change when `version` is not the newest
  major of the host's `cluster_name` in `pg_lsclusters` (the cluster still on an
  older major: upgrade it first; a newer major holds it: deploy that one), when
  its cluster is not on `port` or an older major is still online, when
  `pg_lsclusters` fails, and when cluster directories exist that it does not list. paperless no longer forces PostgreSQL 17: its
  dependency takes the host's major, only the port must match the application.
  Lets a host move its cluster to PostgreSQL 19 with `pg_upgradecluster` and
  then deploy `version="19"` (ops-control `postgres_install_version`).

- docs: design and class-B plan for root writes in service homes
  (`docs/plans/root-writes-in-service-homes.md`). During a deploy root writes
  by path into directories a service user owns (`sync_tree` with `--chown`,
  `files.put`, `system_user` directories, recursive `chown`); a compromised
  service could redirect those writes. The plan: root does not write below
  service-writable directories at all, the code sync and file operations run
  as the service user, root-owned files move out. No behaviour changes with
  this entry; chesslab is the pilot and follows separately.

- graphyard core: Grafana gets a read-only InfluxDB v2 token for its Flux
  datasource (graphyard's `Graphyard InfluxDB (Flux)`). A small Python script
  on the host checks the token recorded in `<env_dir>/grafana-flux.env` (`0600 root`,
  not configurable) and that Grafana runs with it,
  every run (read-only). Without a working token it reuses or creates the
  read-only authorization `grafana.flux_token_description` (default
  `graphyard-grafana-flux-read`, read on the bucket only) with the admin token
  on stdin, deletes only its own other authorizations (active, that description and
  exactly `read` on the bucket; no other credential is touched) and writes the
  env file;
  then, or when Grafana lacks the recorded token, the runtime restarts. Requests
  bypass proxies and refuse redirects. Compose passes the file to Grafana as an
  optional `env_file` (`GRAPHYARD_INFLUX_FLUX_TOKEN`), which needs Docker
  Compose 2.24.0 or later (now checked before the container takeover). Proving
  that a recorded token is Graphyard's needs InfluxDB to list token values
  (2.7; with hashed tokens the deploy stops with a message instead). The
  token never reaches the controller.

- dns: the DDNS updater logs one line per run when nothing changed
  (`DDNS result: ... wan=<IPv4>,<IPv6>`) instead of about 13; any update,
  error or public mismatch still logs the whole run. This keeps a short
  `ddns_interval` (ops-control moves macmini to 1 minute with TTL 60) from
  flooding the journal. The TTL reaches the records with their next address
  change, so resolvers may still keep that change's old answer for the former
  TTL once; the timer itself may also fire up to its accuracy window late. A deploy replaces `/usr/local/bin/ddns-update`.

- django_site: a hardened Django unit gets `RuntimeDirectory=django-site/<unit>`
  and `Environment=XDG_RUNTIME_DIR=/run/django-site/<unit>`. Gunicorn 25.2+ puts
  its control socket there instead of `~/.gunicorn/`, which `ProtectSystem=strict` keeps
  read-only: Villa Kunterbunt on staging (Gunicorn 26) logged "Control server
  error: [Errno 30] Read-only file system" at every start. The Next.js and
  worker units are unchanged. A deploy rewrites the unit and restarts the site.

- fractal_monitoring: opt-in `retired_mc_absent` (default `False`) removes
  `/usr/local/bin/mc` when it is exactly the MinIO client release the removed
  replication lag monitor installed (RELEASE.2025-08-13T08-35-41Z, by sha256);
  any other file at that path refuses the deployment, an absent one is a no-op.
  Never set it on an Echoport host (Echoport installs the same release there).

- traefik_release: the patch-line resolver admits a line change. When the
  owner moves the policy one minor ahead (`3.7` -> `3.8`), a host still on
  the directly preceding line takes the newest eligible release of the new
  line, `M.m.0` included, under the same cooldown, asset and checksum checks.
  Any other line (older than the preceding minor, another major, newer than
  the line) is still refused; a downgrade stays impossible.

- homeassistant: optional `matter_server_bluetooth_adapter` (default `None`).
  Set to an adapter id, the Matter unit runs `matter-server --bluetooth-adapter
  <id>`, so the server commissions new Matter devices over BLE itself (the
  dashboard's "Commission new Thread device") when a phone app's handover to
  Home Assistant fails. Unset renders the unit unchanged; setting it restarts
  the Matter server once. Details: `docs/services/homeassistant.md`.

- vibe_coding: zellij is replaced when `zellij --version` differs from the
  pin. The former `which zellij` check only installed it on a host without
  zellij, so pin moves never reached macmini (it ran 0.43.1).

- vibe_coding: zellij 0.46.1 (from 0.46.0; patch release of 2026-11-24 with
  fixes and the new `zellij events` CLI command). Archive digests equal the
  GitHub asset digests; binary digests equal the release's `.sha256sum` files
  (musl, x86_64 and aarch64). A deploy replaces the binary.

- postfixadmin: PostfixAdmin 4.0.7 (from 4.0.5; security releases 4.0.6 and
  4.0.7: stored XSS CVE-2026-121551 and CVE-2026-127178, admin username
  enumeration, MFA/recovery hardening). Archive sha256 equals the GitHub asset
  digest; its non-vendor files equal the tag's signed commit `199f4980`. A new
  `_mail_web/releases` manifest built like the earlier ones (the builder
  reproduces the 4.0.5 manifest byte for byte); 4.0.5 becomes `previous_only`.
  The selected PostfixAdmin manifest now names its schema (`schema` 1852) and
  admitted upgrade sources (`upgrade_from` 1851) instead of the hard-coded 1851:
  at an admitted older schema the apply runs the selected release's
  `public/upgrade.php` once with PHP-FPM stopped and requires the exact target
  schema, also when the code is already current. On PostgreSQL 1851 to 1852 only
  sets `config.version`. The backup manifest default `postfixadmin_version` is
  4.0.7. Rollback and details: `docs/services/postfixadmin.md`.

- logyard: Loki logs at `warn` instead of `info` (`server.log_level` in
  `loki-config.yml.j2`). Its per-query info lines during obs-daily-pack's
  06:30 run made journald suppress 4,000-11,000 docker.service messages a
  day, other containers' lines included. Vector's default `min_levels`
  already dropped Loki's lines below `warning`, so with the default filters
  nothing that reached Loki is lost. A deploy restarts Loki once.

- rustfs: pinned RustFS 1.0.6 (GitHub release of 2026-11-15, tag commit
  `de9009d88264`) instead of 1.0.4. Archive digests from the release's
  `SHA256SUMS`, provenance subjects and asset digests (re-checked 2026-11-23);
  binary digests from the single archive member (`config.py`). A deploy
  replaces the executable and restarts RustFS once. Environment unchanged:
  `RUSTFS_SCANNER_CYCLE` stays the normal cadence between cycles (1.0.6 may
  insert a short retry after a deferred cycle) and
  `RUSTFS_TIER_FREE_VERSION_RECOVERY_ENABLED` is still read; since 1.0.5 the
  first scanner cycle after a restart with a warm usage cache starts after
  `min(cycle, 60 s)`. The Echoport provisioner container test pins the
  `rustfs/rustfs:1.0.6` image by digest.
  Replication targets need `s3:DeleteObjectVersion` on the replicated
  buckets: since 1.0.5 RustFS authorizes replicated deletes carrying a source
  version ID (delete markers too) that way (docs and the local replication test policy).

- snappymail 3.1.4 (from 3.0.0; signed archive verified with the release
  key): a new `_mail_web/releases` manifest built like the earlier ones (the
  builder reproduces the 3.0.0 manifest), 3.0.0 becomes `previous_only` for
  the in-place update; every owned `application.ini` key exists in 3.1.4.

- paperless: Paperless-ngx 3.5.1 (from 3.4.2) with the verified release
  checksum. Migration `documents.0028` drops the derived django-treenode
  columns (a rollback needs the pre-upgrade database backup); the search
  schema and fingerprint are unchanged (byte-identical search source), as are
  the environment template, the psycopg pins and the fido2 1.1.3 pin. See
  `docs/services/paperless.md`, "Paperless-ngx 3.5.1 upgrade". A release
  change now stops the active Paperless units before packages and migrations
  (the rollout restarts them), so old processes never run against the
  migrated schema.

- Toolchain pins (2026-11-23): uv 0.13.9 everywhere ops-deploy pins uv
  (`UvInstallConfig`, `HomeAssistantUvConfig`, `PaperlessUvConfig`, MeTube's
  explicit selection, which was 0.13.4; checksums from the release's
  `.sha256` files, equal to the GitHub asset digests). Python 3.14.10 for
  the daybook services, Home Assistant, MeTube (was 3.14.0), Voxhelm and the
  Voxhelm remote worker; uv 0.13.5 has no 3.14.10 download, so these deploys
  need uv 0.13.9 (the Homebrew uv on the Macs, the pinned uv elsewhere).
  shell_basics chezmoi 2.74.2 (checksums from `chezmoi_2.74.2_checksums.txt`).
  vibe_coding: Neovim 0.12.6, lazygit 0.66.3, rustup 1.29.3, zellij 0.46.0
  (archive and binary checksums from the release; zellij and rustup are
  installed only when missing, so an existing host keeps its version).

- obs_daily: a signature window that is still at the 2,000-line limit after
  five halvings (about 11 minutes) is read again without its loudest
  `service` stream, up to three streams. That stream's lines from the first
  answer stay as a sample (lower-bound counts); every other stream is read
  in full, and the day enters the baseline. One note per host and stream
  says how many windows that took. Before, every such window kept its day
  out of the baseline: RustFS replication resync errors on fractal and
  macmini (2026-11-19/20, `remove_object failed: AccessDenied`, up to
  28,000 lines per 5 minutes) and short scanner bursts on production
  (2026-11-20/21) left 2026-11-19..22 incomplete, so the baseline stopped
  growing and every pack had `logs.signatures` errors. Only a window still
  at the limit after three streams (or whose answer at the limit holds only
  streams already left out), or one too large or unanswered, keeps a day
  incomplete now.
- obs_daily docs: the triage on the Studio now runs on Claude
  (`claude-opus-5-5`, claude-katharina account) instead of Codex (owner
  2026-11-21: no OpenAI use); raw log text from the pack and the `query`
  answers therefore reaches Anthropic instead of OpenAI. Docs only; the
  module itself is unchanged.

- rustfs: with `status_port` the replica probe unit
  (`rustfs-replication-lag-check.service`) sets
  `RUSTFS_MONITOR_CRITICAL_EXIT=0`, so a probe run that wrote every status
  file exits 0 with a critical job (was 2) and no longer fails the unit; the
  status endpoint already reports the level to Nyxmon. On 2026-11-20 a four-hour replication queue on
  macmini (version purges released by the replicator policy fix) failed the
  unit 36-49 times and put obs_daily's "Systemd restart loops" critical next
  to "RustFS Replica macmini": one cause, two pages. A crash or a failed
  readiness check still fails the unit; a replica without the endpoint keeps
  the failed unit as its alert. Takes effect with the `rustfs_replica` deploy.

- macos_ssh_tunnel: `ThrottleInterval` 300 s (was 60 s). While the relay
  (Atlas) was offline, the Studio's client UAT tunnel exited 255
  after its 10-second connect timeout about eight times per ten minutes and
  held Nyxmon's "Studio launchd crash loops" check critical (889 runs by
  2026-11-21). A tunnel that was up longer than 300 s still reconnects at once.
- logyard: file sources take `fingerprint: checksum` by default (was
  `inode`). With `device_and_inode` a log created by logrotate can get the
  inode of the `.1` file that `delaycompress` compressed and removed a moment
  earlier; Vector then matched that file's stale checkpoint and resumed at its
  offset, so macmini's rspamd log shipped nothing after the rotation of
  2026-11-21 (it would have resumed only once the new file passed 1.78 MB).
  The checksum of the first line follows both `create` and `copytruncate`.
  The next `logyard_vector` deploy re-keys the checkpoints: each file source
  starts again at the end of its file (lines written during the restart are
  not shipped). `fingerprint: inode` stays available for files whose first
  line repeats.

- obs_daily: `non_systemd_hosts` names hosts that ship logs but run no
  systemd (the macOS Studio, whose log files Logyard ships since
  2026-11-19). The status endpoint's `unit_loops` neither queries them for
  restart loops nor lists them in `no_pid1_hosts`; it reports the active
  ones under `non_systemd_hosts`. Before, the Studio kept `unit_loops.ok`
  false. Any other host without PID 1's lines is still a coverage gap.
- obs_daily: `obs_ctl.py timemachine` keeps the Studio's Time Machine probe
  report (agent-stuff `tools/tm-guard`: whether `tmutil status` answered,
  phase, progress, seconds a running backup went without progress, the
  cross-check against the newest band write in its bundle on fractal) as
  `timemachine.json`, and the status endpoint reports it as `timemachine`
  (`tmutil_ok`, `stalled_seconds`, `cross_check_ok`, `age_seconds`, and a
  `state` for the reader, where `disabled` is a normal state). Follow-up of
  the stall of 2026-11-19/20 (ops-control
  `runbooks/time-machine-client-stall.md`); ops-control registers the Nyxmon
  check.
- logyard: the Vector producer ships log files beside journald (`files`,
  docs/services/logyard.md "Log files"), each under its own `service` label
  with `source_type="file"` through a second Loki sink, read from the end on
  the first start. Parsers: `traefik` (JSON and common log format; query
  values, the referer and token-like path segments are not shipped; 5xx, no
  response, 401/403/407/429, routed 4xx and slow requests always, everything
  else sampled one in `sample_rate`), `postgres` (no DETAIL/STATEMENT/QUERY/
  CONTEXT/HINT, no checkpoint or autovacuum lines), `fail2ban` (no per-attempt
  `Found` lines), `echoport` (no DEBUG, no idle scheduler ticks) and `plain`.
  `acl` grants the Vector user read access with ACLs where a directory or
  file is closed to it (without following links, without widening masks);
  `fingerprint: checksum` follows copy-and-truncate rotation. On macOS
  (`darwin`, `journald: false`) the fragment joins the Homebrew Vector of
  Graphyard's Darwin deploy and restarts its launchd job. Every message,
  journald included, now also passes a best-effort redaction (URL user
  information, query strings, `&`/`#` pairs, bearer and Basic credentials;
  a defence in depth, not a guarantee: docs/services/logyard.md lists what
  it does not catch). Guaranteed are only the Traefik fields (no query
  values, no referer) and the PostgreSQL scrubbing. The next
  `logyard_vector` deploy rewrites the fragment and restarts Vector on
  every producer, also without `files`.
- graphyard, openclaw: Grafana, InfluxDB and the OpenClaw gateway log to the
  host journal (Docker's `journald` driver, tagged with the container name),
  which Logyard ships as `service=<container name>`; `docker logs` keeps
  working. The next `graphyard` and `openclaw` deploys rewrite the compose
  file and recreate those containers.
- compose_app: `log_driver: journald` per service (default unset: the
  daemon's json-file); a service whose `log_driver` changes is recreated by
  the next deploy.

- obs_daily: the signature pass of the daily pack survives Loki closing a
  connection without an answer. Loki's query frontend splits each query into
  1-hour pieces whose answers pass inside Loki over gRPC with a 4 MiB limit;
  on 2026-11-19 a piece of 5,000 RustFS lines of about 1.2 KB on fractal
  exceeded it, Loki dropped the connection, and the whole `logs.signatures`
  section failed in both of the day's runs. The signature pass now asks for
  at most 2,000 lines per query (from 5,000; the unit-restart query and the
  `unit_loops` status keep 5,000), and a dropped connection narrows the window
  like an answer above 64 MiB; a window still not answered at about 11
  minutes is skipped with a note and keeps its day out of the baseline. After
  40 unanswered windows in one pack the section fails as before, so a Loki
  outage is not split into thousands of queries; the earlier days it had
  read completely are kept, so the next run continues the backfill. The next `obs_daily` deploy
  uploads the new `obs_pack.py`; nothing else changes.

- voxhelm: the source sync also excludes the SQLite sidecars (`db.sqlite3-*`:
  `-journal`, `-wal`, `-shm`) in `voxhelm_sync_excludes`, next to
  `db.sqlite3`. The live database runs in rollback-journal mode; before this,
  the sync's `--delete` could unlink the hot journal of a write in flight,
  and a writer crashing in that moment would have left a half-written
  transaction without its journal. The next `voxhelm` deploy sends one more
  `--exclude`; files and services change only as before.

- mail_backend: Dovecot waits at start, at most
  `dovecot_time_sync_wait_seconds` (new, default 60, 0 removes it), for the
  synchronised clock through a drop-in `ExecStartPre=-/usr/bin/timeout 60
  /usr/lib/systemd/systemd-time-wait-sync`, then starts anyway. On macmini
  Dovecot had killed its processes after a backwards clock jump at boot
  (2026-11-16). The next `mail_backend` deploy writes the drop-in and reloads
  systemd (when it changed the file, and whenever systemd's loaded unit,
  by `DropInPaths` and `ExecStartPre`, is not the wanted one or the probe
  fails);
  Dovecot is not restarted for it. With the wait enabled the deploy stops
  unless `/usr/lib/systemd/systemd-time-wait-sync` is an executable regular
  file (set 0 to opt out).

- ssh_guard: new `sshd_remove_cloud_init_dropin` (default `false`). With
  `password_authentication: "no"` and the timed revert it removes cloud-init's
  `/etc/ssh/sshd_config.d/50-cloud-init.conf` (`PasswordAuthentication yes`,
  which sorts before `99-ssh-guard.conf` and would win) in the same
  transaction as the drop-in; a revert restores it with its owner and mode.
  The deploy refuses a file that is not a regular, readable, small ASCII file
  holding only `PasswordAuthentication` lines, and the host program removes it
  only while it still has the probed content (`expect_sha256`, a new optional
  field of `absent` steps, checked against the snapshot before anything is
  armed and again before the removal). A file missing while planning gets a
  step marked `expect_absent`, so the host refuses if it appeared since; the
  read-only plan names such a deviation as one refused step. Hosts without
  the option probe and deploy as before; hosts with a timed revert get the
  updated `ssh-guard-tx` installed on their next ssh_guard run that has a
  change to apply.

- New base deploy `darwin_log_trim` (macOS): a root LaunchDaemon that once a
  day copies each listed launchd log of at least `max_bytes` (50 MiB) to a
  compressed generation (`keep` 5), empties the original in place and keeps
  the writer appending at offset 0, since newsyslog can only rename a file
  launchd keeps open. Needs `/usr/bin/python3` (the program is standard
  library, Python 3.9). Logs must be canonical paths below `/private/var/log`
  in directories that are root's alone (no group/other write, no ACL); others
  are refused or skipped at run time, and the deploy refuses a host where the
  directories of the program, plist, marker or job log, or the installed
  program or plist, are not root's alone. Label and paths are fixed. For Studio's
  Voxhelm logs (`voxhelm.log` 276 MB, `worker.err.log` 150 MB, mostly
  heartbeat lines). `docs/base.md`.

- echoport: the cron jobs' logs under `<home>/logs` are rotated by
  `/etc/logrotate.d/echoport` (weekly or from 50M, 12 compressed copies, as
  the service user; new `logrotate_enabled`,
  `logrotate_keep`, `logrotate_max_size`; the path is fixed). Nothing rotated them before; on
  macmini `scheduler.log` had reached 263 MB and `cleanup.log` 111 MB. The
  next `echoport` deploy writes the file; no restart.

- logyard vector: the remap takes `level` from the application's own output
  when it carries one (OpenThread's `[W]` for `otbr-agent`, gunicorn's
  `[ERROR]` tag, JSON `level` including pino's numbers or else `severity`,
  the top-level logfmt `level=` or else `lvl=`) and from journald's PRIORITY otherwise; entries of Docker's
  journald log driver get the container name as `service` (Loki's own logs:
  `logyard-loki`, was `docker`); `session-<n>` units and systemd's generated
  transient units (`run-u<n>`, `run-r<32 hex>`, `run-p<n>-i<n>`) collapse to
  `session` and `run`. New `min_levels` (default `logyard-loki: warning`,
  `otbr-agent: notice`; a configured map replaces it) keeps lines below a
  per-service level out of Loki.
  Before: about 175,000 Loki info lines a day came back into Loki as
  `level=error` (99 % of all errors), RustFS's ~180,000 JSON `ERROR`/`WARN`
  lines and GoToSocial's ~31,000 `level=ERROR`/`WARN` lines arrived as info,
  OTBR shipped ~195,000 info lines a day (28 % of macmini's volume) and
  `service` had ~1,400 `session-<n>` values a day. The next
  `logyard_vector` deploy rewrites the fragment and restarts Vector on each
  host.

- RustFS replica monitor: a non-empty replication queue alone (object count
  and size within tolerance) no longer makes a job critical at once. Its level
  follows how long parity has been missing (`parity.marker`): `ok` below the
  new job setting `queue_warning_minutes` (default 30), `warning` from there,
  `critical` from `parity_critical_hours` (default 1 h). Object or size
  deltas beyond tolerance, lag beyond `critical_hours`, stale markers and
  probe errors stay critical at once. `status.json` gains `warning_reasons`
  and `parity_breach_seconds`, the journal line `warnings=` and
  `parity_breach_seconds=`. Backup bursts had paged the replica's status
  endpoint (`ok: false`) for 10-50 minutes several times a day although no
  data was missing. The next `rustfs_replica` deploy rewrites the script and
  the jobs file.

- voxhelm: batch URL inputs default to 16 GiB (`voxhelm_batch_max_download_bytes`,
  was 512 MiB, which overrode Voxhelm's own 16 GiB default since 1b39853 and
  refused multi-hour recordings fetched by URL) and the per-try timeout is now
  rendered explicitly as `VOXHELM_BATCH_URL_FETCH_TIMEOUT_SECONDS` from the new
  `voxhelm_batch_url_fetch_timeout_seconds` (default 3600 s, Voxhelm's default).
  Both are refused before connection unless positive. Sync URL limits are
  unchanged.

- Rust releases (`rust/scripts/release.py`): the builder images pin rustup
  1.29.2 (CVE-2026-111943, as mailgun-relay's, nyxmon's and graphyard's
  `local_release.py`) and, in the APT step before rustup-init is downloaded,
  require `ca-certificates` of at least USN-8944-1 (`20260816ubuntu0.22.04.1`,
  `20260816ubuntu0.24.04.1`) or DSA-6572-1 (`20250419+deb13u1` on debian 13)
  and a CA bundle without either root of the 2026-10-21 incident (every CA
  OpenSSL loads from it, `TRUSTED CERTIFICATE` blocks included). Any other
  base image is refused. The releases published so far (software-live 0.1.3
  and the eight imported from ops-library) were built before this change.
  `docs/changelog.md`: removed a second orphaned merge marker line.

- delve: new `storekit_allowed_environments` (`None` by default, not rendered),
  rendered as `DELVE_STOREKIT_ALLOWED_ENVIRONMENTS` into `delve.env`: the App
  Store environments whose transactions may unlock Pro (delved from podcast
  `04c410da`; unset means Production only). Validated: known names, non-empty,
  no duplicates, StoreKit enabled.

- haushalt: new service for daybook's family finance dashboard
  (`services/haushalt`, its own uv project inside daybook), until now deployed
  by its own pyinfra script in its own repository. Same host layout as before
  (user `haushalt`, `site/web`, `data/db.sqlite3` outside the synced tree,
  gunicorn on `127.0.0.1:10067`, route `haushalt.yml`), so taking a host over
  moves nothing; the route gains the shared edge-header deletion and gunicorn
  `--forwarder-headers=` like every other ops-deploy route and unit.
  Beyond opaq_app's shape: a missing, non-regular or non-rollback-journal
  database fails the deploy before any change instead of being initialized
  empty (only a fresh host gets an empty database, created before its
  environment file); root records the database's identity in
  `/var/lib/ops-deploy/haushalt/` before migrate and checks it afterwards, so
  a database replaced meanwhile stops the run before the restart and blocks
  later runs until an operator checked it; the database is handed back to the
  service user through file descriptors without following links; and a
  root-owned marker in the same directory, written before any change, makes
  the next run finish a rollout an interrupted run left pending. Unlike
  opaq_app it has no migration probe (it would open the live database while
  planning): migrate runs on changes, a new database or venv, or a pending
  rollout, as the old script did (`docs/services/haushalt.md`).

- opaq_app: the port preflight, `/healthz` check and route checks
  (`RouteChecks`, login redirect, allowlist 403) moved unchanged into
  `ops_deploy.services._login_app`, shared with haushalt;
  `ops_deploy.services.opaq_app.RouteChecks` still imports. Same operations,
  names and commands.

- rustfs: optional `scanner_cycle_seconds` (60 to 604800) writes
  `RUSTFS_SCANNER_CYCLE` to `/etc/default/rustfs`. RustFS 1.0.4 starts a new
  background scanner cycle 60 s after the last one at its default speed; on the
  macmini replica every cycle ran into the 1800 s cycle runtime budget and the
  next started a minute later, so the scanner ran almost
  without pause (about 0.9 CPU cores, about 480 MiB of usage-cache writes a
  minute). Unset leaves the environment file byte for byte as before
  (`docs/services/rustfs.md`, "What runs").

- rustfs: optional `tier_free_version_recovery: false` writes
  `RUSTFS_TIER_FREE_VERSION_RECOVERY_ENABLED="false"`. RustFS 1.0.4 walks every
  bucket for tier free versions up to every 10 minutes even without a remote
  tier (upstream #8758, fixed in 1.0.5). The default (true) leaves the
  environment file unchanged. Disable it only on servers without a tier
  configuration; the role does not check for tiers created outside it.

- chesslab: new `trusted_proxy_hops` (`0` default, not rendered; `1` renders
  `CHESSLAB_TRUSTED_PROXY_HOPS="1"` into `.env`). With `1` Chesslab keys its
  login address window on Traefik's right-most `X-Forwarded-For` entry instead
  of `127.0.0.1` for every client, so one client can no longer lock all logins
  (chess also adds a global ceiling of 200 attempts per 5 minutes). Opt in only
  where Traefik trusts no incoming forwarded headers and deletes header-name
  aliases; enabling it rewrites `.env` and restarts chesslab once.

- llama_server: optional `source_build` (`LlamaSourceBuild`: tag, full commit,
  repository). The detector's pinned llama.cpp build is built from source as the
  non-root service user and published root-owned under
  `/opt/llama-server/llama.cpp-<build>`, independent of Homebrew's `llama.cpp`,
  which `whisper.cpp` upgrades move (on the Studio the wrapper refused the
  upgraded formula and the job crash-looped since 2026-10-28). Source mode fixes
  the layout, checks the root-only directory chains (including ACLs), holds one
  deploy lock for the whole apply, publishes wrapper/key/plist on fresh inodes,
  and never executes or opens build artifacts as root. `launchctl enable` now
  runs before `bootstrap` in both modes. Homebrew mode is otherwise unchanged
  (`docs/services/llama_server.md`, "Source build"). The verified build number and short
  hash are passed to CMake (`LLAMA_BUILD_NUMBER`, `LLAMA_BUILD_COMMIT`), so the
  build label does not depend on `git rev-parse --short`, whose length grows
  with the upstream repository.

- gunicorn ignores client-set forwarder headers in every role that starts it
  with a fixed command line: archive, daybook_operations_api, homelab,
  opaq_app, paperless, weeknotes_home and work_app pass
  `--forwarder-headers=` in their unit's `ExecStart` (django_site keeps its
  per-site switch `app.accept_forwarder_headers`, default `true`). gunicorn
  otherwise accepts the `SCRIPT_NAME` and `PATH_INFO` headers from a loopback
  peer (Traefik), and `SCRIPT_NAME` becomes the mount prefix stripped from the
  request path; with the empty list it drops both. Second layer behind the
  route macro `_edge.j2`, which deletes them at the edge (`docs/traefik.md`,
  "Second layer: gunicorn ignores forwarder headers"). The option needs
  gunicorn 23 or newer (22.0 refuses it): the new read-only check
  `require_gunicorn_forwarder_headers` (`services/_gunicorn`) stops the deploy
  of those seven roles, and of a django_site site with the switch off, before
  the unit is written or restarted unless the venv holds exactly one gunicorn
  23 or newer (it reads the dist-info name and runs nothing). It runs after
  the role's in-place dependency sync: a failed check leaves the synced venv,
  the running process and the old unit in place. homelab's unit now runs
  `uv run --no-sync gunicorn`, so systemd starts the checked venv instead of
  resolving again. paperless's runtime check counts a gunicorn older than 23,
  or one without readable version metadata, as missing and installs
  `gunicorn>=23`; for missing or malformed version metadata it first runs a targeted
  `--reinstall-package gunicorn` (new runtime key `gunicorn_repair`). The django_site
  docs, config comment and changelog entry said 22 and now say 23. The new
  drift test `tests/test_gunicorn_forwarder_headers.py` (a source sweep) fails
  any gunicorn launch in a service template (nested templates, a bare
  `ExecStart=gunicorn`, `python -m gunicorn` and `uv run [options] gunicorn`
  included) without the flag, and
  a role that writes its unit before the version check. The unit goldens
  change; each service's next deploy rewrites its unit and restarts it once.
- `docs/changelog.md`: removed an orphaned merge marker line.

- New `services.obs_daily`: the observability routine on the host that runs
  Loki, InfluxDB and Nyxmon. Its daily job looks for problems nobody knows
  about yet: an LLM elsewhere reviews the last 24 hours open-endedly, so the
  module holds no list of known problems and filters nothing.
  `obs-daily-pack.timer` (06:30, as the Nyxmon user) builds a deterministic
  evidence pack that maps the day for that review: a raw sample of what every
  service of every log host said, at any level (newest 100 lines per
  6-hour window, grouped by template with counts and one raw example per
  group, bounded by `sample_budget_bytes`); problem-like log lines grouped by
  template with raw examples against a stored 30-day baseline of counts (new
  and surging templates; the first run fills the baseline from seven earlier
  days); lines per host and service against the 7-day median (changed,
  appeared, vanished, hosts silent for an hour); systemd restarts per unit;
  gauge series whose last-day mean or maximum deviates from their own 14
  days (robust z-score), series that fell silent or appeared; filesystems
  nearly full or filling within 30 days; certificates of every HTTPS host
  Nyxmon probes (plus `tls_hosts`) expiring within 21 days; and Nyxmon checks
  currently not ok. Real host, service and unit names, raw log text included
  (owner decision 2026-11-19, recorded with its residual risk in the service
  doc). Loki's own container logs are filtered out of every log scan (they
  come back through journald as errors). The triage fetches the pack, drills
  down and hands its result back over root SSH through `obs_ctl.py`
  (`pack`, `query`, `deliver`, `launchd`), which does every file access in
  the state directory as the Nyxmon user: `query` runs up to ten bounded,
  read-only queries as the Nyxmon user: LogQL, or InfluxDB series picked by a
  tag selector from which the script builds the Flux itself (no free Flux;
  31-day range, 500 lines or points, abandoned after 65 s, 24 KiB per result);
  `deliver` sends the digest as
  one Telegram message through Nyxmon's `AsyncTelegramNotifier` as the Nyxmon
  user (the sender reads Nyxmon's environment file itself, never through
  systemd as root), records it in `triage.json` and prints `delivered` only
  once Telegram acknowledged it (no queue on the host: the triage keeps an
  undelivered result and sends it again).
  `obs-daily-status.service` serves `GET /.well-known/obs-daily` on
  `127.0.0.1:9123` for Nyxmon: age of the last pack and the last delivered
  triage, failed pack sections, systemd units in a restart or failure loop on
  any log-shipping host (PID 1's own lines in Loki, last hour, refreshed in
  the background), and the age and crash loops of the last launchd report.
  The deploy provisions a read-only InfluxDB token on the host, checks that
  Nyxmon's notifier loads and that the endpoint answers; it never builds a
  pack or sends a message itself (`docs/services/obs_daily.md`).

- software-live 0.1.3 (`rust/software-live`, `software-live-apt` follows):
  a newer Traefik patch inside the patch window of ops-control's Traefik
  patch policy is a notice, not a warning. New optional policy keys
  `traefik.patch_line` and `traefik.patch_window_hours`; the Traefik upstream
  lookup keeps GitHub's `published_at`; while the running release is older
  than the latest of the same patch line and the clock is before
  `published_at + patch_window_hours`, the observation reports
  `notices: ["newer_patch_in_patch_window"]` and `patch_window_ends_at`
  instead of `outdated_running_version`, so `summary.traefik_ok` stays true
  (`rust/software-live/README.md`, "Traefik patch window"). Without the keys
  status and issues are unchanged; the state's `traefik.upstream` and the
  upstream cache now also carry `published_at`. The first release built with
  `rust/scripts/release.py`. Released as `software-live-v0.1.3` (from
  `298aafff`; README release table) and live on all four hosts since
  2026-11-18 (ops-control pin `28e59c65`).

- Rust release downloads come from ops-deploy: the install helper's
  `DEFAULT_URL` (`helpers/templates/rust_release_host.py.txt`), the
  software-live switch's variant URL (new `default_release_url`) and the DNS
  integration harness point at
  `github.com/ephes/ops-deploy/releases/download/<crate>-v<version>/`. The
  eight ops-library releases were published there again byte for byte
  (`just rust-release-import-old`), so every pinned sha256 still matches; an
  installed version is never downloaded again, so no host changes. New test:
  every release in `rust/releases.json` resolves to one of its assets on
  ops-deploy.
  `tests/golden/thermal_monitoring_plans.json`: only the eight stdin hashes
  of the shared Rust host script changed.

- The Rust workspace moved here from the archived ops-library: `rust/` holds
  `echoport-command-guard`, `metrics-httpd`, `software-live` and
  `software-live-apt` with their full history (229 commits from
  `git filter-repo`, merged with `--allow-unrelated-histories`) and, under
  `rust/oracle/`, frozen copies of the 26 ops-library files (Python programs,
  endpoint templates, role defaults) the harnesses compare against
  (`rust/HISTORY.md`). No GitHub Actions: new recipes `just rust-check` and
  `just rust-check-apt` run what ops-library's `rust.yml` ran, and `rust/scripts/release.py` (`just rust-release`,
  `rust-release-publish`, `rust-release-import-old`) replaces
  `rust-release.yml` with a local build in `linux/amd64` containers (no
  network during the build) and an idempotent `gh release` publication that
  never moves a tag or replaces an asset. `rust/releases.json` records the
  eight ops-library releases with their assets and the rewritten commits.
  New `tests/test_rust_workspace.py` (in `just check`): wheel and sdist hold
  nothing from `rust/`, and the frozen Python guard must equal the installed
  `echoport_remote_command_guard.py.txt`. Ruff skips `rust/`;
  `/rust/target/` is ignored. Lock file: `rustix` 1.1.6 (RUSTSEC-2026-0486);
  `deny.toml` ignores RUSTSEC-2026-0543 (chrono unmaintained). Nothing
  installed changes: the release URLs still point at ops-library.

- Traefik compatibility proof (`traefik_tx/proof.py`): an optional
  `candidate_config_base64` (the static config of an `alias` transaction)
  makes the candidate pair start that config instead of the live one; it must
  differ from the live config by exactly the engine's alias delta, else the
  proof refuses before any unit starts. The proof then reports
  `candidate_config_sha256`, which `compatibility()` passes to the engine's
  alias check. Without it the proof is unchanged. First use: the alias
  transaction on marina (ops-control work item `gunicorn-scriptname-header`).

- django_site: new `AppSpec.accept_forwarder_headers` (default `true`, the
  launcher unchanged). `false` adds `--forwarder-headers ''` to
  `gunicorn.sh`, so gunicorn drops a client-sent `SCRIPT_NAME` request header
  instead of taking it as the mount prefix (which shortened the path the app
  sees past any path-scoped edge rule). Needs gunicorn 23 or newer (22.0
  refuses the option; corrected from 22 in a later entry); a site
  that turns it on gets its launcher rewritten and restarts once.

- Traefik routes: every route ops-deploy renders deletes the client-sent
  identity, client-address and path-prefix request headers (`Remote-User` and
  eleven other identity headers, `True-Client-IP`, `Forwarded` and five other
  client-address headers, `X-Forwarded-Prefix` and seven other scheme/prefix
  headers, `SCRIPT_NAME`, `PATH_INFO`; the list in `docs/traefik.md`, "Edge
  request-header hygiene"). The list lives once in the new macro
  `helpers/templates/_edge.j2`; all 34 route templates import it, and the
  environments that render them load templates through the new
  `ops_deploy.core.templates.template_loader`. Templates without a headers
  middleware get a `<name>-edge-headers` middleware (mastodon, opaq_app,
  openclaw, unifi), django_site a per-site `<fqdn>-edge-headers` on both HTTPS
  routers (its shared `sslHeaders` stays unchanged: a changed middleware that
  every site's file defines would conflict while a host has old and new
  files), static_site's headers middleware gains `customRequestHeaders`, and
  Home Assistant's HTTPS router always runs `homeassistant-headers` first. The
  drift test `tests/test_traefik_edge_headers.py` (a source sweep in
  `scripts/affected_tests.py`) renders every route template and fails a router
  that reaches a backend over HTTPS without the deletion. Route goldens gain
  the list; the next deploy of each service rewrites its route file (Traefik's
  file watcher applies it, no restart). `X-Forwarded-For`, `X-Real-Ip` and
  `X-Forwarded-Host/-Port/-Proto` stay Traefik's own.

- native_app routes (Navidrome, Ollama proxy): Traefik deletes the client's
  `Remote-User` and `True-Client-IP` request headers. Navidrome trusted
  `Remote-User` from its loopback peer, which is Traefik, so anyone reaching
  the route could act as any user, including the admin; `True-Client-IP` let a
  client pick the IP Navidrome logs and rate-limits logins by. The next deploy
  of each native route rewrites its file in `/etc/traefik/dynamic/`.

- Default Traefik to 3.7.19 (`TraefikDeployConfig.version`); document the
  verified official Linux archive checksums and the 3.7.18/3.7.19 review in
  `docs/traefik.md`. 3.7.18 is skipped (superseded before its rollout). The
  smoke VM bootstrap installs 3.7.19 and checks its per-architecture digest.
  ops-library is archived, so no Ansible role default follows; historical
  fixtures keep their explicit older versions.

- recorder: the unit sets `MemoryMax=` from the new
  `RecorderConfig.systemd_memory_max` (default `1G`; empty renders the unit as
  before), a backstop for the public chunk-upload endpoint, whose buffers
  recorderd now bounds itself. New `RecorderConfig.upload_buffer_bytes`
  (default `None`: not rendered) sets `RECORDER_UPLOAD_BUFFER_BYTES`. The unit
  is no longer byte-identical to the archived `recorder_deploy` role; the next
  recorder deploy rewrites it and restarts the service.

- Python HTTP endpoints: one idle or slow tailnet client no longer stalls an
  endpoint (ops-control security audit 2026-11-12, E1). The 14 Python servers
  (mail `metrics_httpd.py`, torrent VPN, thermal, Fractal storage and backup,
  Tailscale, OpenClaw, os_apt_maintenance, os_lifecycle (also run by
  nfs_tls_status), DNS metrics, DDNS status, RustFS replication status,
  logyard health, static site) now carry
  the same verbatim block (`services/_metrics_httpd/files/bounded_httpd.py`):
  a thread per connection with at most 32 at once, a 10 s per-read timeout and
  a 15 s total deadline for the request line and headers, armed again for
  each keep-alive request. Before, nine of them served one connection at a
  time without a deadline, and the threaded ones let a client dripping a byte
  inside the read timeout hold its thread forever. `tests/test_bounded_httpd.py`
  starts every script and checks a parallel scrape against idle, half-sent and
  dripping clients, and keeps the copies identical. The scripts' goldens change
  (thermal plans: only the endpoint script's upload hash); each deploy
  rewrites the script and restarts its endpoint unit once.
- `metrics_httpd.py` (mail endpoint): a failing collector answers
  `502 Metrics script failed` and logs its stderr to the journal, instead of
  putting the stderr into the HTTP status line (audit E2: multi-line or
  non-latin-1 stderr broke the response and leaked internal paths).

- UniFi: the unit sets `SuccessExitStatus=143` (template, golden file and a
  unit test). The JVM exits 143 (128 + SIGTERM) when systemd stops it, so
  every restart on macmini logged `Failed with result 'exit-code'`. ops-library
  is archived since 2026-11-17, so this template is no longer byte-identical
  to its `unifi_deploy` role. Redeploy UniFi to rewrite the unit.

- backup: `UsbReplicationConfig.retired_targets` (default `()`, which renders
  the USB script unchanged) lists datasets on the rotating USB pool whose
  source is gone. After the import and key load and before any mount,
  retention or sync, each drive's run destroys every listed dataset that
  exists (`zfs destroy -r`, logged before and after); an absent one is no
  error, a failed destroy fails the run. The config refuses entries outside
  `<pool>/`, entries not strictly below a recursive job's target, and entries
  that are, contain or lie inside another job target, a retention target or
  another retired entry; the script refuses (and destroys nothing) while the
  entry's source below the recursive job's source still exists or a dataset
  state cannot be read. For Fractal: `vault/replica/fast/minio`.

- echoport: the `mc_admin` account provisioner is removed (`McAdminProvisioner`,
  `files/minio_account.py`). `MinioAccount.provisioner` accepts only
  `rustfs_admin`, now its default; `MinioAccount.admin_alias` is removed
  (the model refuses unknown keys: callers drop `admin_alias="local"`). The
  policy file
  path (`policy_dir`), the account, the alias and every rendered file are
  unchanged.
- Echoport runners: the MinIO store is removed from `MinioAccess` and
  `minio_access`. `store` accepts only `rustfs` (now the default), `scoped`
  and `rustfs_account` default to and must be true (the shared alias with the
  MinIO root credentials is gone), and `admin_alias` and `policy_dir` are
  removed (`MinioAccess` refuses unknown keys). `minio_access` no longer
  creates a policy, policy file or user through root's MinIO admin alias; it
  sets the runner's alias and proves the RustFS account through it, as it
  did for `store: rustfs`. A media runner without an alias changes nothing
  any more (it upserted its MinIO user on every run). The MinIO role's
  32-to-40-character secret check went with it; `CHANGEME` is still refused.
  `render_account_policy` is removed. Rendered runner scripts are unchanged.

- daybook_voice_memo_attention_reader: removed. It provisioned the reader
  identity on MinIO through `mc admin`; MinIO is gone and nothing registers
  the deploy any more.

- archive: the MinIO bucket and service-account step is removed:
  `MinioBootstrap`, `ArchiveConfig.minio` (`None` by default and in the only
  caller), `files/minio_bootstrap.sh` and `files/minio_probe.sh`, and the
  refusal of `minio_root_user`/`minio_root_password` secrets. On RustFS the
  bucket and account come from the RustFS deploy. The local media migration
  into the S3 bucket and every rendered file are unchanged.

- fractal_monitoring: the MinIO replication lag monitor is removed:
  `ReplicationLagConfig`, `FractalMonitoringConfig.replication`, the
  `minio-replication-lag-check` service and timer, the lag program and the
  endpoint helper's `lag` mode with its own `mc` download. It was off by
  default and is off in the only caller; nothing else rendered changes. The
  RustFS replication monitor (`services.rustfs`) needs no `mc`, so nothing
  manages `/usr/local/bin/mc` on the storage host any more.

- backup: the MinIO archive pull is removed: `MinioArchiveConfig`,
  `deploy_minio_archive`, the `minio-offsite-replication` service, timer,
  failure unit, script and alert templates, and on the source side
  `BackupSourceConfig.minio_enabled`, `minio_source_path`,
  `minio_command_path`, `deploy_backup_source(minio_public_key=...)` and the
  forced command `minio-offsite-rsync-allow.sh`. `BackupSourceConfig` refuses
  the removed fields (unknown keys fail): callers that passed
  `minio_enabled=False` drop it. The mail pull and its source are unchanged
  (their goldens are byte-identical).

- minio: `services.minio` is removed (the MinIO server deploy, its IAM
  convergence, the policy rollback and user retirement operations, their
  goldens, fixtures and the container harness). MinIO is retired and deleted
  on every host; RustFS is the only S3 store. The pinned `mc` it installed
  now comes from `services._echoport.mc` (`MC_VERSION`, `MC_SHA256`); callers
  of `services.minio.config.MC_VERSION`/`MC_SHA256` read them there.

- mc: `ops_deploy.services._echoport.mc` holds the pinned MinIO Client (`MC_VERSION`
  `RELEASE.2025-08-13T08-35-41Z`, linux-amd64, `MC_SHA256`, `MC_DOWNLOAD_URL`)
  and `install_mc(path)`: `/usr/local/bin/mc`, `root:root 0755`, kept when its
  sha256 matches (no change on a converged host), else downloaded and verified
  with `sha256sum -c` before it replaces the file. The Echoport deploy now
  installs it (before its account and cleanup alias), and so do the Echoport
  runner registrations: the generic runner as before, the `mc` task of the
  deploy-user runners and the root runners and the Daybook operations backup
  whenever the target has an alias. Until now only the MinIO deploy installed
  `mc` on macmini, and the registrations refused while planning without it.
  The alias probes read a missing `mc` as "no alias yet" (`test -e` of the
  client next to the home directory), so a fresh host converges in one run.
  `access.require_mc` is removed.

- tests: the real-PostgreSQL PostfixAdmin round trip
  (`tests/test_postfixadmin_backup_restore.py`) first removes this user's
  orphaned 56-byte PostgreSQL shared memory headers (`ipcs -m`: owner and
  creator the current user, nothing attached, creator PID gone; an unrecognised
  table such as Linux's removes nothing), and SIGTERM/SIGINT run
  `pg_ctl stop -m immediate` for its cluster before the signal reaches pytest
  (`tests/throwaway_postgres.py`). Killed throwaway clusters had filled all 32
  `kern.sysv.shmmni` slots on Studio, so `initdb` failed at `shmget`. Verified
  on Studio: SIGTERM during the fixture leaves no postmaster and no segment.
  Kernel and sysctl settings are unchanged. Test tooling only.

- unifi: the unit sets `RuntimeDirectory=unifi`, `RuntimeDirectoryMode=0750`
  and `RuntimeDirectoryPreserve=yes` like the vendor unit, matching ops-library
  `unifi_deploy`; the golden moves with it. `/usr/lib/unifi/run` links to
  `/run/unifi`, a tmpfs directory that only the vendor unit or init script
  created, so after every reboot of macmini the admission refused with
  `installation_layout_missing_use_ansible` until someone recreated it by
  hand. The directory now exists whenever the controller has started since
  boot and stays after a stop. The unit change makes the next deploy restart
  the controller.

- unifi: the unit's `ExecStart`/`ExecStop` run
  `/usr/lib/jvm/java-17-openjdk-amd64/bin/java` (`unifi_java_home`, the path
  the preflight already requires) instead of `/usr/bin/java`, matching
  ops-library `unifi_deploy`; the golden moves with it. `/usr/bin/java` follows
  the alternatives link, which pointed to OpenJDK 25 on macmini after the
  Minecraft 26.3 switch; UniFi 9.5 accepts only Java 17-24 and exited with
  status 255 on every start after the 2026-11-16 reboot. The unit change
  makes the next deploy restart the controller.

- rustfs: the replication monitor services (`rustfs-replication-heartbeat`,
  `rustfs-replication-lag-check`) wait at boot for the first NTP sync
  (`Wants=`/`After=systemd-time-wait-sync.service`, `After=time-sync.target`)
  and for `<endpoint>/health/ready` (`ExecStartPre=` curl, retries up to
  180 s). The `Persistent=true` catch-up started the lag check on macmini in
  the same second as RustFS, with the clock still 17 minutes ahead, and left
  it `failed` after the 2026-11-16 reboot. fractal_monitoring's
  `minio-replication-lag-check.service` does the same (also `After=tailscaled.service`;
  readiness is `<destination_endpoint>/minio/health/live`), which had failed
  the same way after fractal's reboot; its golden moves with it. Timers are
  unchanged.

- dns: `DnsConfig.ddns_static_records` (`DdnsStaticRecord`: `name`, `a`, `aaaa`)
  pins names of the DDNS zone to fixed addresses; `ddns-config.json` always
  carries `static_records` (empty by default, so both goldens gain that key).
  The updater and its config template are the byte-identical copies of
  ops-library `dns_deploy`: static records are written and read back like the
  WAN records, an empty set removes the type (NODATA instead of the wildcard),
  and every `dig` answer is judged by its header (SERVFAIL, REFUSED, a timeout
  or a missing `aa` flag fail the query instead of reading as empty).

- Echoport runner backup scripts and two host helpers no longer name Ansible
  in their comments ("Deployed by ops-deploy (pyinfra) from ops-control",
  "configuration from the deploy", "deploy-templated" defaults); code is
  unchanged. Every runner script's sha256 in
  `tests/golden/echoport_runner/runner-sha256.json` is re-recorded, and the
  macmini live hash in `test_echoport_runner_generic.py` moves with it: the
  next deploy of each runner rewrites its `backup.py` once. The Home
  Assistant helper `files/custom_component.py` and software_live's
  `files/software_live_impl.py` change in a comment and a docstring only.
  Docs that still described Ansible as current (htpasswd reuse, the macmini
  Python note, UniFi's credential difference, the runner hashes and the Home
  Assistant status line) now say it in the past.

- Tests: the owned native integration harnesses no longer use Ansible, so
  nothing in ops-deploy installs or runs it. Per harness:
  - `dns`: the phase that rendered the retired `dns_deploy` role (ops-library
    `56495f7`, Ansible core 2.21.5) over the converged host is replaced by a
    credential seed: an independently generated htpasswd bcrypt hash, after
    which the first deploy and its repeat must still be no-ops. The role's
    bytes are pinned by `tests/golden/dns`. `dns-integration.yml` no longer
    checks out ops-library or installs ansible-core (`ROLE_SOURCE` and
    `ANSIBLE_PLAYBOOK` are gone).
  - `graphyard_conditions`: the Ansible seed repeat and the pyinfra repeat
    after it are removed, with `ansible_seed.py.txt` and the ansible-core
    install; the other pyinfra repeats and recoveries stay.
  - `linux_apps`: the `encrypted_volume_prepare` role run after pyinfra (and
    its pyinfra repeat) is removed; the encrypted-volume phases stay.
  - `software_live`: the coexistence phase with the ops-library role is
    removed, with the Ansible and ops-library install in `run.sh`.
  - `minio`: deleted (hosted guest, KVM route, maintenance fixture and their
    unit tests): MinIO is being retired and its backups move to RustFS.
    `minio/user_retirement` stays; it is pyinfra only.
  - `homeassistant` and `paperless`: deleted, with `homeassistant-native.yml`,
    `paperless-native.yml` and their fixture unit tests (13 test modules).
    Both bootstrapped their guest with the original ops-library role and
    alternated role and typed runs to qualify the takeover of Ansible-built
    hosts, which is complete; rebuilding them on a typed bootstrap would be a
    new harness that needs new native runs. The service docs link the last
    commit that has them.

  The kept harnesses are not rerun yet; their recorded runs predate this
  change. `templates/rust_release.py.txt` no longer imports
  `ansible.errors.AnsibleFilterError` (it raises `ValueError`, which hosts got
  already because they have no Ansible) and drops its `FilterModule` and the
  Ansible-result adapter `rust_release_pin_records`, which no step used; its
  test now asserts the text names no Ansible at all. Hosts get the new script
  text on stdin; behaviour is unchanged, and the eight shared Rust
  host-script stdin hashes in `tests/golden/thermal_monitoring_plans.json`
  are re-recorded (nothing else in it changes). OpenClaw's
  `variables.ansible_bool` is renamed `to_bool` (same behaviour: Ansible's
  `bool` filter, which its vendored templates rely on).

- Daybook runtime: the `Adapter` list of `daybook_operations_runtime` admits
  `remarkable.reading.v1`, Daybook's reMarkable reading lane, so a profile
  declaring that kind validates; the contract test covers it.
- Tests: the OpenClaw fixtures (`tests/fixtures/openclaw/production` and
  `audio-disabled`) no longer carry private data. The family name, first
  names, the real assistant system prompt and user profile and the real
  Telegram user ids are replaced with neutral placeholders (an example
  assistant and household, `Person A`/`Person B`, ids `100000001` and
  `100000002`, the `partner` account). The golden hashes of the files built
  from them (`SOUL.md`, `USER.md`, `imap_accounts.json`, `smtp_accounts.json`)
  and the `openclaw.json` allowlist are re-recorded; deploy code is unchanged.
  Earlier commits still hold the old values in history.

- Tests: the Ansible parity and role-oracle tests are retired. Every deploy
  runs on pyinfra, so they only kept a frozen Ansible render that nothing
  produces any more. Gone: `tests/parity/` (475 files, 1.2 MB: vendored role
  templates, tasks and defaults, recorded role renders, digests and the
  generators), `tests/test_ops_library_drift.py` and its role manifest, every
  `OPS_LIBRARY_PATH`-gated oracle, every test that rendered a vendored
  template, the hash pins of `src/` templates against role digests, and
  `just test-parity` with its `.venv-parity` (delete a leftover
  `.venv-parity/`; the suite no longer uses ansible-core). The pyproject
  ruff/mypy excludes and the `ansible` mypy override for the parity data are
  gone too. Where a parity test protected host state (a file whose bytes
  hosts carry, so that the next deploy neither rewrites it nor restarts a
  service), a golden test replaces it: `tests/goldens.py`'s
  `assert_golden` compares the current render with `tests/golden/<service>/`
  (recorded from unchanged `src/` after the parity tests passed, so the bytes
  equal the role's output; `OPS_DEPLOY_UPDATE_GOLDEN=1` re-records after an
  intended change, see [Testing deploys](concepts/testing.md#golden-host-files)).
  The `*_parity.py` modules became `*_golden.py` (`test_traefik_parity` is
  `test_traefik_route_golden`; `test_traefik_tx_parity` is
  `test_traefik_tx_scenarios`, run against the port engine only, with its
  former two-engine comparisons pinned as recorded outcomes). Behavioural
  tests stay; where one derived its expectation from vendored role YAML
  (removal and backup defaults, directory order, selectors), the expectation
  is now literal. Files vendored from ops-library under `src/`
  (`services/*/files`, `infra/files`, `*.py.txt`, the software estate
  templates) stay and are ops-deploy's own. Fixtures that held a home LAN
  address, domain or tailnet name (openclaw, Home Assistant, vaultwarden) now
  use documentation addresses and `example` names. `just test`: 16,273
  collected (15,502 passed, 771 skipped) before, 15,251 (14,875 passed, 376
  skipped) after.
- Tests: faster again without testing less. `just test` uses
  `--dist worksteal` (tests, not files, are handed out, so
  `tests/test_drive_fan_control.py` no longer bounds the wall time) and keeps
  bytecode in `~/.cache/ops-deploy/pycache` (`PYTHONPYCACHEPREFIX`, with
  `PYTHONDONTWRITEBYTECODE` unset), so collection and the Python children the
  tests start no longer recompile the package. New `tests/stubs.py`: on macOS
  the first exec of a newly written file costs 0.2-0.6 s (more under load;
  also in a plain login shell), so `stubs.install()` writes each distinct stub
  executable once per run and hard-links it where a test wants it; 22 test
  files and fixture modules use it (`tests/traefik_tx_fixtures.py`, Mastodon, UniFi, MinIO,
  drive fan control, ...), some with a stub that now finds its state or log
  next to itself instead of having a test's path written into it.
  `test_backups_mount_snapshot`'s timeout test runs its fresh stubs once
  before the 1 s timeout (it failed on a loaded machine and always alone).
- Tests: new `just test-changed`, the test files `scripts/affected_tests.py`
  selects for the working-tree change (import closure, files named by
  modules, package and path rules, always-run sweeps; the whole suite for
  core packages, `conftest.py`, widely used helpers, project files and
  anything it cannot map). Checked against a full run with coverage contexts
  and a trace of the files each test file opened, ran and imported. An inner
  loop only: `just test` or `just check` before each commit stays mandatory.

- Daybook runtime: the `Adapter` list of `daybook_operations_runtime`
  admits `remarkable.notes.v1`, Daybook's adapter for its reMarkable notes
  lane, so a profile declaring that kind validates. A contract test checks
  the session-starting work adapters (`catalog.work.v1`,
  `paperless.intake.v1`, `remarkable.notes.v1`).
- `services.dns_metrics_endpoint`: port of ops-library's
  `dns_metrics_endpoint` role (authoritative-DNS collector, timer and
  authenticated endpoint, with the metrics-httpd switch). The role's
  templates are vendored byte for byte and checked by
  `tests/test_ops_library_drift.py` (role recorded at ops-library
  `7e94e551`); its `validate.yml` checks are the config's validation. New
  `tests/test_dns_metrics_endpoint.py` (template parity in three variants,
  every validation, first, converged and changed deploys on the fake host).
  ops-control's `dns_monitoring` service (the former
  `deploy-dns-monitoring.yml`) needs an ops-deploy pin that includes it.
- Traefik transactions: the engine (`infra/traefik_tx/engine.py`) ports the
  rest of ops-library's reference engine (3110a0f1): `enroll`, `alias`,
  `metrics_bind` and `acme_storage` (with `validate_alias`,
  `validate_metrics_bind`, `validate_acme_storage`, `certificate_set`,
  `acme_preflight`, `tls_fingerprints` and `verify_tls_fingerprints`), with
  the reference engine's checks, records, refusals and files; `PORTED` is now
  every reference action. A `rollback_archive` policy also applies to the
  static config actions. The transport and the host runner stage every action
  but `inspect`, and the safe-restore unit restores an interrupted static
  config transaction from its `original` config (always with a restart; for
  `acme_storage` it then requires the recorded TLS fingerprints). New
  `tests/test_traefik_tx_config.py` compares the new actions with the
  reference engine on the fake host and the replaced functions one by one.
  ops-control drives all transaction recipes through this engine now; it
  needs an ops-deploy pin that includes this change.
- Tests: faster without testing less. The `ssh_guard_tx` revert test runs a
  copy of the program with `QUIESCE_WAIT` rewritten from 60 to 2 seconds
  (asserting exactly one replacement of the value 60);
  `tests/test_base_ssh_guard_tx.py` drops from about 80 s to about 23 s.
  `traefik_tx` proof: the API poll interval is the new `POLL` (0.5 s, as
  before), passed to the proof in its spec; the proof tests patch it to
  0.05 s with `SETTLE`/`PATIENCE` at 0.1/0.25 s, so
  `tests/test_traefik_tx_proof.py` drops from about 56 s to about 21 s. The
  suite (`just test`, 9 workers on an M5 Max) now takes about 100 s.
- Tests: new `just test-parity`, the suite with `OPS_LIBRARY_PATH` (default
  `../ops-library`) in its own `.venv-parity` with `ansible-core==2.21.5`
  (not in the dev group), so the parity, drift and role-oracle tests have a
  recipe. Template-parity loops over a
  glob now fail on an empty glob (`test_hdparm_tune_boot`,
  `test_fractal_services`, `test_archive_parity`). CI installs `age`, so
  the Vaultwarden backup tests that encrypt with a throwaway key run there.
  The PostgreSQL fixture of `test_postfixadmin_backup_restore.py` retries
  `pg_ctl start` on a fresh port when the probed one was taken meanwhile.
- Drift manifest: `minio_backup` recorded at ops-library `ff722ea6`. Its two
  changes since `44a532ba` (metadata-only by default with a refusal of a full
  copy onto the root filesystem; secret redaction and the root-password scan
  of metadata backups) touch the backup flow, which ops-deploy does not port;
  the part it mirrors, the pinned `mc` install (`mc_install.yml` and the
  `mc_*` defaults), is unchanged. Nothing to port.

- Tests: `just test` (and so CI) runs the suite in parallel with
  pytest-xdist (new dev dependency `pytest-xdist`, `--dist loadfile`). It
  starts half as many workers as there are CPUs (rounded down, at least
  one), so several suites can share a machine; `PYTEST_JOBS` overrides the
  count (`PYTEST_JOBS=auto` for one per CPU), and `just test -n 0` runs
  serially. On an 18-core M5 Max the suite drops from about 12 minutes to
  about 2½. No test asserts anything different; four fixes make the suite
  order-independent: the new `tests/conftest.py` restores pyinfra's global
  context after each test (a deploy that raised left its `State` installed,
  so `test_homeassistant_precise_dry_run.py` failed after such a test) and
  the process umask (a host program run in-process left `0o077`, so
  `test_sync_tree.py` saw `0700` directories); two parametrized echoport
  token tests get stable `ids` (their tokens embed `time.time()`); and the
  PostgreSQL fixture in `test_postfixadmin_backup_restore.py` starts
  `initdb`/`pg_ctl` with `LC_ALL=C`, so it no longer errors when no locale
  is set.

- `minecraft_java`: the unit's vanilla `ExecStart`, the Forge wrapper
  `start-forge.sh` and the Forge installer run the configured JDK,
  `/usr/lib/jvm/java-<java_version>-openjdk-<java_arch>/bin/java`, instead of
  `/usr/bin/java`. New `java_arch` (`amd64` default, or `arm64`). After the
  package install the deploy checks that this binary exists. Background:
  Minecraft 26.x needs Java 25, and installing `openjdk-25` moves the
  `/usr/bin/java` alternative away from the Java 21 that Forge 1.20.1 needs, so
  a later switch back to Forge would have started on the wrong Java. Existing
  hosts get a changed unit (and in Forge mode a changed wrapper), so the next
  started deploy restarts the server once.

- `rustfs`: new `traefik_api_aliases` (default empty, route unchanged). Each
  alias joins `traefik_api_host` on the same two routers, with the same
  backend, middlewares and `internal_ip_ranges`; Traefik 3 takes one domain
  per `Host()`, so the rule becomes `(Host(api) || Host(alias) …) && (ClientIP
  …)`. Aliases need `expose_via_traefik` and must differ from the API host
  and from each other. ops-control uses it to serve the neutral
  `s3.home…` name with `rustfs.home…` as alias.
- `minio`: new `traefik_api_internal_only` (default off, route unchanged),
  mirroring ops-library's `minio_traefik_api_internal_only`: both S3 API
  routers answer only `internal_ip_ranges`. The vendored template and its
  parity hash follow the library.

- `samba_share` / `samba_timemachine`: new `restrict_anonymous` (`0`, `1` or
  `2`, default `2`) on `SambaBaseConfig`. The config helper writes `restrict
  anonymous = <value>` directly after the `[global]` header, before every
  include. A single well-placed line with another value is rewritten in
  place; duplicate lines or one after an include are commented out (`#
  ops-deploy: managed global replaces: ...`). With `2`, anonymous users
  can no longer list the shares (`smbclient -L <host> -N`). An smb.conf change
  that touches only this managed line records the reload debt, so the rollout
  runs `smbcontrol all reload-config` instead of restarting smbd and nmbd;
  combined with any other smb.conf change it still restarts. An smb.conf whose
  text is current but whose owner or mode is not is now also fixed with a
  reload instead of a restart. `SambaSharesConfig` refuses a guest share
  (`guest_ok`, or `guest ok`, `public` or `guest only` in `extra_options`)
  while `restrict_anonymous` is `2`. The value is per host but enforced by
  both roles: on a host with both, give them the same value (a difference is
  not detected) (ops-control: Fractal).
- `samba_share` / `samba_timemachine` smb.conf repair: global settings now
  stay in `[global]`. Before, the snippet `include` lines sat at the top of
  `[global]`, and Samba parsed every later global line (the vfs_fruit block,
  the distro's log, `server role`, PAM and guest settings) into the last
  included share. The config helper now moves owned includes and every
  include of `snippet_dir` (the request carries it) to the end of `[global]`,
  directly before the next section, in their existing order; other includes
  stay. It comments out the distro's `map to guest` (unless `never`) and
  `usershare allow guests = yes` in `[global]` (`# ops-deploy: no guest
  access: ...`), so no guest access starts to apply. The managed vfs_fruit
  block in `[global]` keeps only the global-only options (`fruit:model`,
  `fruit:nfs_aces = no`); the share options (`vfs objects`, `fruit:metadata`,
  `fruit:posix_rename`, `fruit:veto_appledouble`,
  `fruit:wipe_intentionally_left_blank_rfork`, `fruit:delete_empty_adfiles`)
  move into the Time Machine snippet, so other shares do not start loading
  vfs_fruit. While the managed block still holds share options (a host from
  before this change), every deploy except `samba_timemachine` refuses
  ("deploy samba_timemachine first"); the Time Machine deploy repairs the
  whole file alone, rewriting smb.conf and restarting smbd and nmbd once
  (ops-control: Fractal). The helper's failure message now names the reason
  for its own refusals.
- `infra.dsstore_cleanup` (new; `DsStoreCleanupConfig`,
  `deploy_dsstore_cleanup`): a nightly systemd timer that removes macOS
  `.DS_Store` files below the configured directories
  (`find <dir> -xdev -type f -name .DS_Store -delete`, the count logged to
  the journal), for Samba shares where a `.DS_Store` veto would break Finder
  copies. The oneshot service is confined to the directories
  (`ProtectSystem=strict`, `ReadWritePaths=`); the deploy only enables and
  starts the timer (default `*-*-* 22:30:00`) and never runs the cleanup;
  `state="absent"` removes it (`docs/dsstore-cleanup.md`; ops-control: the
  share `media` on Fractal).
- `samba_share` / `samba_timemachine` rollout: a batch that changes only share
  snippets (smb.conf current) now reloads the running daemons with
  `smbcontrol all reload-config` instead of restarting smbd/nmbd, so open
  sessions such as a running Time Machine backup survive; the durable debt
  record carries `"action": "reload-config"` for that case. Changes to
  smb.conf still restart, a recorded restart debt is never downgraded, and an
  unknown record is refused (ops-control: the `media` share on Fractal vetoes
  macOS `._*` and `.DS_Store` files).
- `samba_share`: `SambaSharesConfig.groups` (`SambaShareGroup(name, gid)`)
  creates the Unix groups the shares need (for `force_group`) as system groups
  with a fixed gid, and refuses when the name or the gid is already taken
  otherwise (ops-control: the writable Samba share `media` on Fractal with
  group `media`, gid 965, matching macmini's media group over NFS).
- New NFS deploys for moving macmini's media tree onto Fractal over NFSv4.2
  with RPC-with-TLS and client certificates (ops-control
  `docs/MACMINI_MEDIA_ON_FRACTAL.md`, slices 2 and 3):
  `infra.nfs_export` (`NfsExportConfig`, `NfsExport`, `NfsExportClient`,
  `deploy_nfs_export`) renders `/etc/exports.d/<name>.exports`
  (`<path> <host>(<options>,fsid=<n>)`), installs `nfs-kernel-server`, writes
  `/etc/nfs.conf.d/ops-deploy.conf` with `[mountd] manage-gids=n` (Ubuntu's
  `y` breaks group writes; mountd and nfs-server restart only when that file
  changed), runs `exportfs -ra` only when an exports file changed and checks
  `exportfs -v` read-only; ZFS `sharenfs` is not used.
  `base.nfs_client_mount` (`NfsClientConfig`, `NfsClientMount`,
  `NfsHostsEntry`, `deploy_nfs_client_mount`) installs `nfs-common` and adds
  `/etc/hosts` lines whatever its `enabled` flag (refusing a foreign line for
  the address or name), and with the flag on renders, enables and starts one
  `.mount` unit per mount (`Type=nfs4`, `_netdev`, `TimeoutSec`,
  `WantedBy=remote-fs.target`) plus an optional ordering-only
  `docker.service.d` drop-in (daemon-reload only, Docker is never restarted),
  after asserting the sealed mount point (empty, `root:root`, `0000`,
  immutable, not a mount point; an `nfs4` mount of exactly `what` is the
  idempotent case, anything else refuses); with the flag off the units and
  drop-ins are stopped, disabled and removed. `base.tlshd` (`TlshdConfig`,
  `tlshd_operations`, `deploy_tlshd`) installs `ktls-utils`, the private CA,
  the leaf certificate and key (`secret_file`, regular files), `tlshd.conf`
  and a drop-in that binds the CA over the system bundle for `tlshd` alone
  (tlshd 0.9 has no trust-store option), restarts `tlshd` when one changed and
  checks the binding read-only in its mount namespace. All apt installs run
  with needrestart suspended in list mode and re-enable `zfs-share.service`
  and `remote-fs-pre.target` if they were enabled before.

- New `base.default_qdisc` (`DefaultQdiscConfig`, `deploy_default_qdisc`):
  `fq_codel` as `net.core.default_qdisc` (`/etc/sysctl.d/60-default-qdisc.conf`,
  applied with `sysctl -w` only when the running value differs) and as the
  root qdisc of each listed interface (`tc qdisc replace dev <iface> root
  fq_codel` only when `tc qdisc show` does not already show it), plus an
  enabled oneshot `default-qdisc.service` that sets the root qdiscs again at
  boot: an interface the initramfs brings up (remote LUKS unlock with `ip=`)
  keeps the kernel's `pfifo_fast` under `mq`, whatever the sysctl says. A
  converged host plans no change. See [Base deploys](base.md#default_qdisc).

- `services.jellyfin`: with `mounts_required`, the packaged unit gets the
  drop-in `/etc/systemd/system/jellyfin.service.d/mounts-required.conf`
  (`[Unit]`, `RequiresMountsFor=<paths>`); with an empty list a leftover
  drop-in is removed. A change runs `systemctl daemon-reload` only; Jellyfin
  is not restarted for it.

- `services.metube`: a non-empty `mounts_required` renders
  `RequiresMountsFor=<paths>` in the unit's `[Unit]` section (the same line
  as ops-library's new `metube_mounts_required`; the vendored role template
  is updated). An empty list renders no line, so the unit is byte-identical.
  `mounts_required` now accepts only plain absolute paths (letters, digits,
  `_ . -`), as Jellyfin's does. Adding mounts changes the unit and is a
  guarded rollout with a restart.

- New `services.nfs_tls_status`: a per-host NFS-over-TLS status report for
  Nyxmon. A root exporter (Python stdlib, `ProtectSystem=strict`, on a timer)
  writes `/var/lib/nfs-tls-status/status.json`: whether the configured units
  are active (`systemctl show`), whether each configured mount is present
  with the expected type, source and options (`/proc/1/mountinfo`, e.g.
  `xprtsec=mtls`) and its mount unit active, and the days left on each
  certificate (`openssl x509 -enddate`). An endpoint serves it in
  metrics-httpd's `json-file` mode (Python or the pinned Rust server, basic
  auth, Tailscale bind; `port` has no default).
  `NfsTlsStatusConfig.check_conditions()` gives the json-metrics rules (units
  and mounts critical, certificates a warning below `warn_days`, default 60,
  and critical once expired, the report's age a warning);
  `deploy_nfs_tls_status_check` upserts the check into the Nyxmon of another
  host, like `deploy_thermal_check`.

- `services.rustfs`: `RustfsConfig.traefik_upstream` (`host:port`) points the
  Traefik route at a RustFS on another host (the default stays this server's
  `bind_host:api_port`); `RustfsReplicationMonitor.status_port` (replica role
  only) adds `rustfs-replication-status.service`, a loopback endpoint
  `GET /.well-known/rustfs-replication` that summarizes the lag/parity probe's
  state per request (`ok`, `warning`, `critical_jobs`, per-job reasons and
  ages) for a Nyxmon json-metrics check; the monitor deploy now removes the
  other role's monitor units (and an undeclared status unit) after a host
  changed its role. `port_preflight` takes the owning unit.

- `base.echoport_command_guard`: `scratch_forced_command()` no longer refuses
  impl `shadow` or `rust`. The restore scratch key's line always runs the
  Python guard in `--restore-scratch` mode (the Rust guard has no such mode,
  and the Python guard is installed with every impl), so a host with the
  scratch key can run the deploy key's line in shadow or Rust mode. Retiring
  the Python guard on such a host (PLAN.md S12) needs the scratch port first.

- certifi/pip security floors for the services that sync through `uv_sync`:
  archive, chesslab, echoport, fastdeploy, nyxmon, weeknotes_home and
  work_app call `require_lock_floors` on the source they sync, while
  planning, so a `uv.lock` that locks certifi below 2026.10.19 or pip below
  26.2.2 fails the deploy before any operation; right after `uv_sync`,
  `verify_trust` checks the venv read-only on every run, so a run after a
  failed check checks again and a venv synced in an earlier run is covered
  too. mailgun_relay does the lock check for its rsync source and runs
  `verify_trust` for both Python methods (not a restart input). This is the
  pattern django_site and metube already use; `uv_sync` and the shared layer
  are unchanged. toyweb (no lock) and the deploys with their own sync step
  (homelab, graphyard, opaq_app, the daybook services, voxhelm) are not
  covered yet.

- `base.uv_install` (Linux): converge `uv` and `uvx` independently (a
  current `uv` with a missing or other-version `uvx` reinstalls the pair, and
  the install step now fails unless both report the pinned version); repair
  owner and mode of a kept pair on every run; never run a canonical binary
  that is foreign-owned, group/other-writable or not executable, but replace
  it with verified bytes; refuse a directory at the canonical path; never
  downgrade: a consistent newer pair is kept (before, a deploy pinning an
  older uv, such as metube's 0.13.4, replaced the host's newer one), and a
  newer pair that needs a reinstall fails the deploy. Home Assistant's
  `install_uv` pre-check uses the same trust test and keeps a newer uv. New
  `aliases` (`UvAliasConfig`): explicitly approved compatibility paths become
  root-owned links to the canonical pair; an
  existing file there is replaced only when its owner and sha256 are the
  approved ones and is moved aside, not deleted. Darwin is unchanged.

- `services._echoport_runner` (`daybook_operations`): the vendored Daybook
  operations backup bridge follows ops-library: the upload and the verify
  download get 300 seconds per attempt, up to three attempts 30 seconds apart,
  in one shared 900-second budget (the other commands keep 240 seconds), and
  report `upload_timeout`, `upload_failed`, `verify_timeout`, `verify_failed`
  or `transfer_budget_exhausted` when every attempt failed. The object store
  proxies the HEAD of a new key to its replication target; with the replica
  unreachable that took about 135 seconds on MinIO (2026-11-05) and 10 to 81
  seconds on RustFS 1.0.4 in a lab run. The parity test pins the new bridge
  hash.

- `services.torrent_vpn_metrics_endpoint`: the collector tells a leak from a
  failed probe. `vpn.egress_ok`/`vpn.provider_exit` are `0` only when the exit
  IPv4 equals the host's or the provider denies the exit, and `null` when a
  probe got no answer; new `vpn.probe_failed`, `vpn.probe_errors` and
  `vpn.probe_failures` (consecutive failed runs, in
  `site_path/probe-state.json`; `null` while that file cannot be written,
  flagged by `vpn.probe_state_ok`). Public-IP lookups fall back to
  `ip_fallback_urls` (default `https://ipinfo.io/json`) and every failed probe
  is retried once after `probe_retry_delay` seconds (default `5`). Before, any
  failed curl reported `0` and paged as a leak. See
  [Leak versus failed probe](services/metrics_endpoints.md#leak-versus-failed-probe).

- UniFi routine integration workflow: runs on the `ubuntu-22.04` image inside a
  disposable systemd `ubuntu:24.04` container. MongoDB 8.0 refuses the
  `ubuntu-24.04` image's 7.0.0 kernel (SERVER-121912); the container keeps the
  routine's noble userland on the older image's 6.8 kernel. See
  `tests/integration/unifi_routine/README.md`.

- `services._echoport_runner` and `base.echoport_command_guard`: restores into
  a scratch destination. The vendored guard follows ops-library: a
  `--restore-scratch` mode for a second key that allows only a scratch
  restore's commands inside `<root>/.restore-scratch-*` (no `systemctl`, no live
  path, no `rsync --delete`; `rm -rf --` of a scratch dir on descriptors as the
  root's owner); the live key's decisions are unchanged.
  `EchoportCommandGuardConfig.scratch_forced_command()` is that key's forced
  command. The vendored `marina_staging_backup.py.j2` and the new include
  `_restore_scratch.py.j2` follow ops-library, and the villakunterbunt fork
  includes it too: `ECHOPORT_ACTION=restore-scratch` restores with the scratch
  key into the scratch dir, verifies the copy against the archive and removes
  it; both runners' backups report `"capabilities": ["restore-scratch"]`. See
  [Restore into a scratch destination](services/echoport_runner.md#restore-into-a-scratch-destination-_restore_scratchpyj2).

- `base.echoport_command_guard`: the Rust guard of ops-library's
  `echoport_remote_command_guard` role is ported. `impl` takes `python`,
  `shadow` or `rust`; `rust_version`, `rust_sha256`, `rust_local_archive`,
  `rust_install_root` and `rust_keep_versions` install a release
  (`helpers.rust_release.install_release`) and check it on the host (root owns
  the whole path, root:root 0755, the Rust `--check-policy` accepts the policy)
  before the policy is written. `forced_command()` returns the shadow and rust
  commands. The new `deploy_echoport_command_guard_confirm` is the role's
  `confirm_live.yml`: verify the written line (and the binary's version), then
  move the pin and prune old releases, protecting every version a line names.
  With `impl: python` every Rust step only warns. ops-library's
  `plugins/filter/echoport_guard.py` is vendored for the live-state parsing
  (drift-checked). No host pins a release yet. See
  [base: echoport_command_guard](base.md#echoport_command_guard).
- `helpers.rust_release`: `pin_release`/`prune_releases` take `soft` (a
  failure is reported and the deploy goes on); `pin_release` returns its probe
  output and its operation; a step in a prune's `after` that did not succeed
  skips the prune.

- `infra.ipv6_stale_socket_reaper` (new): a small daemon that closes TCP
  connections stuck on a withdrawn global IPv6 address (`ss -K`) as soon as the
  router announces a new prefix, instead of letting them hang until
  `tcp_retries2` gives up (about 16 minutes). It fixes the nightly 16-minute
  `Self.Online = false` of tailscaled on fractal and macmini after the
  FRITZ!Box reconnect. LAN peers, deprecated privacy addresses and a prefix
  without a replacement are left alone. See
  [IPv6 stale socket reaper](ipv6-stale-socket-reaper.md).

- `services.homeassistant`: with `manage_matter_server`, install the pinned
  `chip-ota-provider-app` 2025.9.0 (`home-assistant-libs/matter-linux-ota-provider`,
  the release python-matter-server's Dockerfile pins) to `/usr/local/bin`,
  root:root 0755. python-matter-server starts it from `PATH` for device firmware
  updates; native installs failed with `FileNotFoundError`. The download is
  checked against a sha256 per architecture before it replaces anything; a
  file with the pinned checksum is kept and nothing restarts. New runtime fields
  `matter_server_ota_provider_{version,url_template,checksums,path}`; the removal
  deletes it (`remove_matter_ota_provider`). The parity copies of the
  `homeassistant_deploy` defaults and `matter_server.yml` and of the
  `homeassistant_remove` role follow ops-library. See
  [Matter OTA provider](services/homeassistant.md#matter-ota-provider-chip-ota-provider-app).

- `services._echoport_runner` (`gotosocial-backup`): the vendored
  `gotosocial_backup.py.j2` follows ops-library: the archive carries only the
  media of the local accounts (`storage/<account id>/` of every account
  without a domain, read from the snapshot and checked as ULIDs), not
  GoToSocial's remote media cache, which it re-fetches on demand. On
  production that cache was 1.5 of the 1.6 GB in every nightly archive. The
  manifest records the copied accounts and `remote_media_cache: excluded`.
  After a restore, `gotosocial-admin media prune all --dry-run=false`
  (service stopped) fixes the cache states of the remote media the archive no
  longer carries; see [gotosocial](services/gotosocial.md).

- `base.echoport_command_guard`: port of ops-library's
  `echoport_remote_command_guard` role with `impl: python` (the forced-command
  guard of the deploy@macmini backup key). It installs the role's guard program
  byte for byte, renders the policy like `to_nice_json` (identical to the live
  files on staging, production and marina), checks the policy on the controller
  with the same guard code and on the host with `--check-policy` before it
  replaces the live one, and exposes the forced command and a parser for the
  key's live line (`confirm_live.yml`). The Rust guard (`shadow`/`rust`) is not
  ported; those settings are refused. The drift manifest records the role and
  the vendored program. See [echoport_command_guard](base.md#echoport_command_guard).

- Reboot-safe periodic timers: `ddns-update.timer` (`services.dns`),
  `minio-replication-lag-check.timer` (`services.fractal_monitoring`) and the
  RustFS replication monitor timer (`services.rustfs`) add `OnActiveSec` and an
  `OnCalendar` backstop (new fields `ddns_on_calendar`,
  `ReplicationLagConfig.timer_on_calendar`, `RustfsReplicationMonitor`'s
  `timer_on_calendar`; default `*:0/5`) plus `Persistent=true`, like the
  torrent VPN collector timer. With only `OnBootSec`/`OnUnitActiveSec` a timer
  started after `OnBootSec` whose last run predates the boot stalls at
  `NEXT n/a`. The recorded template digests in `tests/parity` follow.

- `services.software_estate_publisher` (Linux removal): disabling a unit
  passes `running=False`. pyinfra's `systemd.service` defaults to
  `running=True`, so the removal started an idle publisher service or an
  inactive timer before deleting it, and the final unload check could fail.

- `backups.run_echoport_backup` takes `artifact="manifest"` for targets that
  store a prefix with a `manifest.json` instead of one object (the rclone media
  runners). Before, only the single-object `mc stat` check existed, so every
  successful run of such a target was reported as a failed verification. The
  manifest gate checks Echoport's run record of the reported run, the
  manifest (its SHA-256 against the run's checksum, target, bucket, prefix,
  bytes, count) and an `mc du` of the objects (count and bytes, not empty).
  No checksum over the objects is claimed: the result's `checksum_sha256`
  stays `None` and `manifest.manifest_sha256` covers the manifest file only.
  The default `artifact="file"` is unchanged. See
  [Manifest artifacts](backups.md#manifest-artifacts).

- `services.software_estate_publisher` (macOS): status and verification now
  open and read the credential as the owner, as `publish.py --check` does, so
  a credential the owner cannot read (for example mode 000) is `pending` and
  fails verification instead of passing the metadata checks.

- `services._echoport_runner.generic`: the registration of the generic runner
  `echoport-backup` (ops-control `register-echoport-backup.yml`): ops-library
  `echoport_backup`'s `sqlite3` package, pinned `mc` and runner, then one
  scoped MinIO account and root `mc` alias per target, in the playbook's
  order. The runner, `config.json` and the sudoers rule are what the role
  wrote on macmini (read 2026-11-10, sixteen targets), and a host the
  playbook left plans no mutating operation. A host without `mc` is refused
  while planning; the retired shared alias is removed once, not per target.
  The parity record gains `echoport-backup-macmini`. See
  [Echoport runners](services/echoport_runner.md#the-generic-runner-generic).

- `services._echoport_runner`: vaultwarden-backup's own scripts.
  `files/targets/vaultwarden.py` is the register playbook's converge task
  with its token task under `if SERVICE_TOKEN:` (refuses an Echoport without
  `schedule_required` and a paused or disabled target; a retired declaration
  disables the target and clears its schedule and token; `RunnerTarget`
  refuses a service token with a declaration other than `present`, as the
  playbook issues one only then).
  `files/nyxmon/vaultwarden.py` is its Nyxmon upsert (checks Nyxmon's
  columns, refuses a disabled check of a present target, disables it when
  retired). `NyxmonScript` gains `extra_environment` (the playbook task's
  `DECLARATION_STATE` and `ALLOW_REENABLE`, in argv like the database path;
  names that look like a secret or shadow the others are refused) and
  `require_database` (a missing Nyxmon database stops the deploy while
  planning instead of skipping the step). The stand-in Echoport manager in
  the tests gains `get`. See
  [Echoport runners](services/echoport_runner.md#playbook-nyxmon-scripts-nyxmon).

- `services.software_estate_publisher`: the macOS status and verification
  now require a usable credential (private regular file of the owner, single
  link, at most 4096 bytes, in a private directory) for every present
  publisher, not only when the deploy provisions the writer. Before, a deleted
  credential on Studio, which gets no writer, left the publisher `current`:
  the deploy skipped the apply and `publish.py --check`, and the verification
  passed although publishing was broken. Without a writer the apply now
  refuses with the credential's path. See
  [software_estate_publisher](services/software_estate_publisher.md#macos-platformdarwin).

- `services.software_estate_publisher`: Linux removal reads the timer's and
  service's `LoadState` and `ActiveState` from systemd instead of only
  checking for their unit files. Before, units whose files were already
  deleted stayed loaded and scheduled, and the removal succeeded without
  stopping them or reloading systemd. It now stops active units, removes the
  timer's enablement link when its file is gone, reloads systemd for loaded
  units without a file, and fails unless neither unit is loaded or active
  afterwards. See
  [software_estate_publisher](services/software_estate_publisher.md#linux-platformlinux).

- `base.remote_luks_unlock`, `base.boot_visible_i915`: ports of the ops-library
  roles of the same names (enabled path, `grub_ip_param` network method), with
  the role templates' bytes, so hosts they set up show no change.
  `boot_visible_i915.grub_default_entry` and `grub_extra_params` render a
  pinned GRUB default and the unlock `ip=` parameter in the same file. The
  apt cache is refreshed only when `dropbear-initramfs` is missing. See
  [Base deploys](base.md#remote_luks_unlock).

- `base.external_bind_storage`: the bind mount and automount units, engine
  drop-ins and Docker builder cache limit that ops-library's
  `host_storage_migrate` tool leaves after its cutover, byte for byte. It writes,
  reloads and enables; it never moves data or starts anything. See
  [Base deploys](base.md#external_bind_storage).

- `services._echoport_runner.daybook_operations`: the registration of the
  Daybook operations backup bridge (ops-library `daybook_operations_api_backup`,
  `tasks_from: register_echoport`): the bridge (vendored byte for byte), its
  policy, FastDeploy's `config.json` and service row, the sudoers rule, and
  the token and Echoport target through `token_and_target` with the role's
  own target script (`files/targets/daybook_operations.py`). An existing
  target keeps its schedule and status unless `update_schedule` is set;
  `registered_schedule` reads the resulting schedule while planning. A host
  the role left (macmini, read 2026-11-10) plans no mutating operation. See
  [Echoport runners](services/echoport_runner.md#the-daybook-operations-backup-bridge-daybook_operations).

- `services._echoport_runner`: the villakunterbunt-staging runner template is
  forked from ops-library's (`render.FORKED`). Backup and restore now arm the
  service restart before the first `systemctl stop`: before, a failed Django
  stop after a successful Next.js stop skipped the restart in `finally` and
  left Next.js down. The restart also tries every service and raises the
  first failure afterwards, so a Django unit that refuses to start no longer
  keeps Next.js from starting. The parity record keeps ops-library's sha256 under
  `forked_from`.

- `services.graphyard` core: the deploy removes the stale
  `site/src/django/.env` (macmini, 2026-03, world-readable, with the secret key,
  the Influx token and unused `HOME_ASSISTANT_*` values). Every key the code
  reads comes from `/etc/graphyard/graphyard.env`; nothing restarts. See
  [Graphyard](services/graphyard.md).

- `infra.tailscale`: `TailscaleConfig.repo_legacy_deb822_files` removes the
  exact Tailscale stanza from consolidated deb822 files (with a `~` backup)
  after the managed `tailscale.sources` is configured, so staging's
  `staging-trixie.sources` no longer duplicates it (apt's "configured multiple
  times" warnings since the 2026-10-28 deploy). See
  [Infrastructure](infra.md#persistent-network-and-tailscale).

- Echoport runner known hosts (`access.known_hosts_entries`): a register run
  now also removes later identical copies of each name's key line and those
  names' `ssh-keyscan` banner comments, which the register playbooks appended
  on every run until 2026-10-22 (51 + 21 key lines and 70 banners on macmini).
  Other entries are untouched and a clean file stays unchanged. See
  [Echoport runners](services/echoport_runner.md#known-host-accessknown_host).

- UniFi routine integration fixture (`tests/integration/unifi_routine`): the
  MongoDB readiness wait no longer gives up silently after 30 pings; it waits
  up to 180 s for `ok: 1` and otherwise fails with mongod's state and log
  tail. Failing fixture commands report their output tail with the fixture
  passwords redacted instead of a bare `mongosh failed: 1`.

- Echoport unifi runner: the MongoDB password no longer reaches argv, where
  `ps` showed it during every backup and restore. `mongodump`/`mongorestore`
  read it from a private `0600` `--config` file in a `0700` directory below
  the work dir, removed after each call; `mongosh` gets it in its script on
  stdin, with a private `HOME` that disables mongosh logging. Tool errors are
  reported with the password redacted. Re-register the runner with ops-control's
  `just register-one unifi-backup`. See
  [Echoport runners](services/echoport_runner.md#the-unifi-runners-mongodb-password-never-on-argv).

- Add `services.software_estate_publisher` (`SoftwareEstatePublisherConfig`,
  `deploy_software_estate_publisher`): the port of ops-library's
  `software_estate_publisher` (macOS user LaunchAgent, owner or root
  connection) and `software_estate_publisher_linux` (systemd timer) roles,
  including `state="absent"`, which removes only the schedule. The five
  `software_estate` programs and both roles' templates are vendored unchanged
  (`tests/test_ops_library_drift.py`), and the release directory is the roles'
  content hash, so a host the playbook deployed keeps its paths.
  `tests/parity/ops_library_roles.json` records both roles' digests.
  `services.software_live` gains `deploy_nyxmon_checks` (and `upsert_checks`)
  for checks a caller supplies, through the same helper and digest probe; the
  software-live checks are unchanged. See
  [software_estate_publisher](services/software_estate_publisher.md).

- `services._echoport_runner`: the heis-production-backup and
  villakunterbunt-staging-backup runners can be registered with
  `DeployRunnerRegistration`. Their templates are vendored unchanged (the
  parity fixture records their Ansible rendering; the drift test no longer
  skips them). New: `TempDir` (task `temp_dir`), the playbooks' `/tmp/<service>`
  temp dir in place of the work dir for a template without `_work_dir.py.j2`;
  the kept target script `remote_sqlite_site` (both playbooks' upsert);
  `rotation.TokenRotation` (task `token_rotation`), heis's monthly token
  rotation helper, service and timer, with the playbook's texts kept in
  `files/token_rotation/heis_production_backup/`; and ansible-core's `quote`
  filter in `render.render_text`. Unlike the playbooks, the runner goes to the
  libexec layout (the old copy in the services root is removed) and systemd is
  reloaded only when a unit changed. See
  [Echoport backup runners](services/echoport_runner.md).

- `services.opsgate`: `OpsGateConfig.opsgate_retired` (default `false`, not a
  role variable) turns `deploy_opsgate` into a stop-and-keep-stopped route for
  the retired OpsGate: it disables and boots out the runner and API
  LaunchDaemons and verifies on every run that both are unloaded and disabled
  and that the API port refuses connections. Nothing is synced, rendered,
  installed or started; plists, configuration, data and releases stay. See
  [OpsGate](services/opsgate.md#retirement-switch).

- `services.macos_ssh_tunnel`: new `retire_identity` field for
  `state="absent"` (requires `manage_identity`). The removal then follows the
  original client-tunnel removal play: stop and remove the tunnel, revoke every relay
  `authorized_keys` line that ends with `identity_comment` (when `relay_home`
  is set), and only then remove the forwarding identity with the unchanged
  ops-library mutator. A relay failure keeps the identity for a retry. The
  relay program gains a `revoke` request (a missing `~/.ssh` or
  `authorized_keys` counts as revoked); authorization is unchanged. A
  retirement with `relay_home` refuses the default `identity_comment`. Without
  `retire_identity`, `state="absent"` still keeps identity and relay line.
  See [macOS owner-session SSH tunnel](services/macos_ssh_tunnel.md).

- `services.torrent_vpn_metrics_endpoint`: the collector timer now adds
  `OnActiveSec` and an `OnCalendar=*:0/5` backstop (new config fields
  `timer_on_boot_sec`, `timer_on_calendar`, `timer_accuracy_sec`; defaults keep
  the old 30 s / 10 s values). With only `OnBootSec`/`OnUnitActiveSec` the
  timer stalled at `NEXT n/a` after the 2026-11-09 macmini reboot and the VPN
  egress payload went stale until a manual collector start. See
  [Metrics endpoints](services/metrics_endpoints.md).

- Add `services.daybook_voice_memo_work` (`VoiceMemoWorkConfig`,
  `apply_voice_memo_work_state`): the disabled branch of ops-library's
  `daybook_voice_memo_work_deploy` on Studio's root connection. It disables
  `de.wersdoerfer.daybook.voice-memo-work`, boots it out when loaded, proves it
  absent from the owner's Aqua domain and, when retired, deletes its plist;
  with the owner logged out only the disable override is persisted, as in the
  role. `enabled: true` is refused (the role's enabled branch is not ported;
  memo work runs as the operations supervisor's `memo-work` source). A
  directory at the plist path fails closed instead of being deleted
  recursively. `tests/parity/ops_library_roles.json` records the role's digest.
  See [Voice Memo work](services/daybook_voice_memo_work.md).

- GoToSocial: release 0.22.2 -> 0.22.3 (2026-10-21; Go 1.26.10 for
  CVE-2026-111943 and a fix for remote accounts masquerading as other remote
  accounts in the dereferencer). No migrations and no config changes; both
  linux checksums come from the release's `checksums.txt`, matching the
  ops-library `gotosocial_deploy` defaults.

- `services.minecraft_java`: port the `minecraft_java_backup` and
  `minecraft_java_restore` roles (ops-library `55a23d33`):
  `MinecraftJavaBackupConfig`/`deploy_minecraft_java_backup` and
  `MinecraftJavaRestoreConfig`/`deploy_minecraft_java_restore`, one host
  program with the settings (and the RCON password) on stdin. The archive
  keeps the role's layout, so either tool restores the other's archives, but
  holds every world of the server, not only the configured one. The backup
  brackets the archive with RCON `save-off`/`save-all flush`/`save-on` while
  the unit runs and never starts a stopped server. The restore's dry run only
  checks and prints the plan; a real restore needs `confirm`, keeps a
  pre-restore copy of each live world (nothing to snapshot on a fresh
  installation), rolls back from the copies when replacing fails and starts
  the unit only when it ran before. `world_name` is required and must be the
  live `level-name`. Deliberate differences from the roles (UTC timestamp,
  no blanket retention or `chmod` of other archives, `server.properties`
  `0640`, links refused) in
  [Backup and restore](services/minecraft_java.md#backup-and-restore). Role
  digests recorded in `tests/parity/ops_library_roles.json`.

- `services.unifi`: port the `unifi_backup` and `unifi_restore` roles
  (`UnifiBackupConfig`/`deploy_unifi_backup`, `UnifiRestoreConfig`/
  `deploy_unifi_restore`). The backup and restore run on the host as one
  Python program with their settings and the MongoDB credentials on stdin
  (tools read a private `--config` file, `mongosh` its script on stdin);
  the archive layout and `metadata.yml` are the role's, so either tool
  restores the other's archives. A restore needs `confirm`; its dry run
  needs no password and changes nothing. A confirmed restore takes a
  safety backup (on a fresh installation: nothing to snapshot), rolls back
  from it when restoring or verifying fails and removes it after a success.
  `required_mount` and snapshot retention as for the other local backups.
  Deliberate differences (a failing dump fails the backup, the live
  `data/db/` is kept, tools are required instead of installed, no
  `tar.zst` or `manual-unf-prep`) are listed in
  [Backup and restore](services/unifi.md#backup-and-restore).

- Mastodon: upgrade the nvm Git tag from v0.40.8 to v0.41.0, keeping
  the pyinfra release and Ansible rollback defaults aligned. Upstream publishes
  no release assets or checksum manifest for this Git-based installation.

- `services._echoport_runner`: restores onto a fresh install no longer fail
  before any change. The unifi runner asks `mongosh` for the database's
  collection count before its safety snapshot: with none it logs "nothing to
  snapshot (fresh install)", goes on, and a failed restore drops the database
  again (Echoport restore run 306 failed on `mongodump --db=unifi` writing no
  dump directory). The minecraft-java runner snapshots the runtime
  directories and config when the world is missing, logs the same, and a
  failed restore removes the restored world and puts those back (run 307:
  "World target missing for safety snapshot"); any rollback also removes
  the runtime directories and optional server files that did not exist
  before the restore. The two templates now live
  here (`render.FORKED`); ops-library's copies serve only the Ansible
  rollback, and the parity and drift tests check that copy against
  `forked_from` in `tests/parity/echoport_runner/expected.json`. For
  ops-control's pyinfra registration of unifi-backup and
  minecraft-java-backup, `RunnerRegistration` gains `required_files`
  (`RequiredFile`, refused while planning when missing: minecraft's mcrcon)
  and `CredentialFile.check="mongodump"` (unifi's login check, the password on
  mongodump's stdin, while planning when mongodump is installed and as a
  read-only step after the file). See
  [Echoport backup runners](services/echoport_runner.md#restores-onto-a-fresh-install-unifi-minecraft-java).

- `services.unifi`: the tightening of existing log entries runs from `/`
  (`cd / && runuser -u unifi -- find ...`). From pyinfra's working directory
  `/root`, which `unifi` cannot enter, GNU find failed to return to its
  starting directory and the first macmini deploy with the log change stopped
  at that step (the directory lock, unit and restart had applied). The
  real-tree test now starts in a directory the user cannot enter.

- `services.daybook_operations_api`: a `validate_only` restore no longer needs
  `confirmed` and `clients_quiesced`. It runs only Daybook's `lifecycle.py
  validate` (the archive is unpacked into a temporary directory below the
  backup root, its manifest checked, the directory removed) and changes no unit,
  so the confirmations, which guard the stop and the restore, do not apply. It
  still needs the archive's absolute path and refuses anything else before any
  command (new message: "Name the archive by its absolute path to validate
  it"); the step is now "Validate the archive (no service change)". A real
  restore keeps all three guards. ops-control's `just restore-check
  daybook_operations_api ABSOLUTE_ARCHIVE` uses this once its pin moves past
  this change.

- `services.unifi`: keep the controller logs private. UniFi 9.5 writes its
  MongoDB connection URI with the password to `/var/log/unifi/server.log` on
  every start, and the directory and its files were world-readable. The unit
  template (byte-identical to ops-library's `unifi_deploy`) sets
  `UMask=0027`; the deploy locks `/var/log/unifi` to `unifi:unifi 0750` and,
  when a probe finds entries readable by others, tightens existing
  directories to at most 0750 and files to at most 0640 as the `unifi` user
  (no symlinks followed), then verifies the result. The first deploy with
  the new unit restarts the controller. See
  [Private logs](services/unifi.md#private-logs).

- Retire Open WebUI: it was removed from macmini on 2026-11-05 and stays
  removed (owner decision 2026-11-09). Removed `ops_deploy.services.open_webui`
  (`deploy_open_webui`, `deploy_open_webui_remove`, the shipped open-webui
  0.7.2 constraints and its templates), `docs/services/open_webui.md` and its
  nav entry, `tests/test_open_webui*.py` (the `encrypted_volume_prepare`
  defaults check moves to `tests/test_encrypted_volume_parity.py`), the
  `open_webui_venv_deploy` template fixtures under `tests/parity/ansible/` and
  the `open_webui_venv_deploy`/`open_webui_venv_remove` entries in
  `tests/parity/ops_library_roles.json` (ops-library keeps the roles). The
  owned Linux fixture (`tests/integration/linux_apps/`,
  `.github/workflows/linux-apps-integration.yml`) now qualifies
  `encrypted_volume` alone. `services.native_app` (`ollama_proxy`) is
  unchanged. The pins `open_webui_version` and `open_webui_python_version` go
  with the module, so ops-control's `software-inventory` no longer reports
  them once its ops-deploy pin moves past this change.

- Pin Grafana to the recorded 12.4.0 image with its registry-verified SHA-256;
  add a regression check requiring a release tag and digest.
  `tests/parity/ops_library_roles.json` records the `graphyard_deploy` digest
  of ops-library 56a344a9, which pins the same image.

- Upgrade Paperless-ngx from 3.2.1 to 3.4.2 using the verified official
  release checksum; the ops-library rollback role is updated separately. Document
  database migrations,
  root-only search schema/rebuild, Poppler thumbnails and removed environment
  settings. The typed runtime follows psycopg-pool 3.3.3 and retries interrupted
  index rebuilds. No deployment or database downgrade is implied.

- Default Traefik to 3.7.17; document verified official Linux archive checksums
  and the 3.7.14–3.7.17 migration review. Keep Ansible rollback and pyinfra
  defaults aligned; no template change is required. Historical routine fixtures
  explicitly retain 3.7.13 with their original checksums; the parity manifest
  follows the companion ops-library role at ae4c6d46. The smoke VM bootstrap
  also uses 3.7.17 and verifies the published per-architecture digest before
  extracting the binary.

- `base.stale_exe_restart`: two fixes for hosts with `unattended-upgrades`.
  The host program no longer counts unattended-upgrades' waiting
  `unattended-upgrade-shutdown --wait-for-signal` helper as a running
  package manager (both show as `unattended-upgr` in `/proc/PID/comm`; the
  command line now tells them apart, and an unreadable one still counts). On
  staging every run since the package was installed on 2026-11-02 waited the
  full 30 minutes and deferred, so no allowlisted unit was ever restarted.
  The deploy also writes `/etc/needrestart/conf.d/61-ops-deploy-stale-exe-restart.conf`,
  which keeps needrestart from restarting `stale-exe-restart.service`:
  needrestart restarts synchronously from apt's `DPkg::Post-Invoke`, and the
  restarted oneshot waited for dpkg to be idle while apt waited for the
  restart. On staging on 2026-11-08 that held unattended-upgrades and the
  dpkg lock for 30 minutes, and the weekly `os-apt-maintenance` run gave up
  after its 300 s lock timeout (exit 100).

- `services.vaultwarden`/`services.snappymail` parity: ops-library da310974
  gives `vaultwarden_deploy` the `vaultwarden_traefik_ip_allowlist` and
  `snappymail_deploy`/`snappymail_shared` SnappyMail 3.0.0, the
  `/snappymail/` restriction, `fastcgi_param HTTPS on` and the
  `ipAllowList`, with the templates this package ships. The vendored
  Vaultwarden route is the role's again (the parity test now requires every
  shipped template to equal its vendored copy and renders an allowlisted
  route against it), and `tests/parity/ops_library_roles.json` records the new
  `snappymail_shared` and `vaultwarden_deploy` digests. No deploy behaviour
  changes.

- New `services.legacy_retirement` (`LegacyRetirementConfig`,
  `RetiredDatabase`, `retire_legacy`): explicit retirement of unmanaged
  legacy accounts, systemd units in `/etc/systemd/system`, extra paths (also an
  application directory directly in `/opt` or `/srv`), groups no remaining
  account uses, and PostgreSQL databases with their owner roles. Everything that still exists is
  archived first into a root-only directory directly below `/var/backups`
  (`0700`; one archive per source, `0600`, tar with numeric owners, checked,
  then published with `ln` so an existing archive is never replaced); only then are units disabled and removed, paths removed
  (Traefik routes under the route lock), databases dropped after their
  `pg_dump -Fc`, then their roles, then the accounts with their homes, mail
  spools and private groups. Nothing running is stopped or killed: an account
  with processes, a lingering user manager or a crontab, a unit that is not
  inactive or not a file in `/etc/systemd/system`, and a database with
  connections or an owner of other databases fail the deploy before any
  change. Accounts below uid 1000 and `root`/`postgres` are refused. A
  converged host gets no operation; a run interrupted after `userdel` resumes
  with the leftover home, mail spool and group. The removal commands check
  processes, linger, crontab, unit state and their archive again. See "Legacy
  retirement" in the services docs.

- `ssh_guard`: new optional `kbd_interactive_authentication` (`yes`/`no`,
  default `None`: no line, every existing drop-in stays byte-identical)
  renders `KbdInteractiveAuthentication` after `PasswordAuthentication` and
  is checked with `sshd -T` like the other directives.

- `services.snappymail`: the loopback nginx site passes `fastcgi_param HTTPS
  on`. SnappyMail 3.0.0 no longer trusts `X-Forwarded-Proto`, so with
  `force_https` every request behind Traefik redirected to itself.
- `services.snappymail`: SnappyMail 3.0.0 (fixes the published 2.38.2
  advisories, among them an unauthenticated SSRF). New verified release
  manifest `snappymail-3.0.0.json.gz` (archive SHA-256 and detached signature
  checked against the SnappyMail release key); 2.38.2 is now `previous_only`,
  so an existing 2.38.2 tree updates in place. 3.0.0 needs PHP 8.2 or newer.
  The nginx site now serves below `/snappymail/` only the selected release's
  `static/` and `themes/`: older release trees kept on disk can no longer be
  run through their `include.php`. New `traefik_ip_whitelist_enabled` (default
  on) and `traefik_ip_whitelist` (default: the tailnet ranges, each a valid IP
  network; an enabled empty list is refused) put PostfixAdmin's `ipAllowList`
  on the SnappyMail router, so other sources get `403`. Both templates now
  differ from the `snappymail_deploy` role.
- `services.vaultwarden`: new `VaultwardenConfig.traefik_ip_allowlist`
  (default empty, each entry an `address/prefix` network). A non-empty list
  adds a `vaultwarden-ipallowlist` `ipAllowList` middleware to the router, so
  only those sources reach Vaultwarden and every other client gets `403`. An
  empty list renders the role's route bytes as before; the maintenance freeze
  route is unaffected.

- `services.echoport` and MinIO IAM: policy comparisons normalize condition
  string values and lists, so server-side ordering (including `weeknotes_home`'s
  two backup prefixes) and single-value spelling no longer report false drift.
  RustFS uses the same comparison rules. Different condition values still
  differ; generated policy documents and their installed bytes are unchanged.
  Account verification now reports a policy that differs from the installed
  document and only suggests detaching policies or groups for user attachment
  or group problems.

- `services.delve`: the operator dashboard (`/admin`) only answers the LAN and
  the tailnet. New `DelveConfig.traefik_admin_ip_allowlist` (default
  `DEFAULT_INTERNAL_IP_RANGES`, each entry a CIDR network) adds a
  `delve-admin` router for `Path(/admin) || PathPrefix(/admin/)` at priority
  200 with an `ipAllowList` middleware, so other sources get `403` before the
  admin login, and the public router excludes those paths (fail closed: a
  dropped admin router leaves `/admin` a `404`). The app API stays public for
  TestFlight testers. Every entry must parse as a CIDR network with a plain
  prefix length (`192.168.1.0/33` or `10.0.0.0/08` are refused). The
  route stays byte-identical to `delve_deploy`'s new
  `delve_traefik_admin_ip_allowlist`; an empty tuple renders the previous
  single-router file.

- `services.mastodon`: the restore honours the archive's media excludes. It
  reads `media_rsync_excludes` from the archive's `manifest.yml` (the paths
  the backup left out, by default the remote-media cache `/cache/***`) and
  passes them to the media restore's `rsync --delete` as `--exclude`, so the
  live paths they match are kept instead of deleted. The empty-media guard
  counts only files outside the excludes, in the archive and in the live
  media: an archive that is `media=EMPTY` because the live media holds nothing
  but excluded paths (every staging archive since May; staging's media is all
  remote cache) restores without `empty_media_confirmed`, and one that would
  delete live files outside the excludes is still refused. An archive without
  a manifest or without the line has no excludes (the previous behaviour;
  the guard then counts every live file); a malformed line stops the restore
  before anything stops. A new "Show the restore report" step logs the
  script's output, so `just restore-check` shows the components line, the
  excludes and the refusal without `-vvv`. `MastodonBackupConfig.media_rsync_excludes`
  now accepts only printable ASCII without `"` or `\` (tabs and non-ASCII
  were allowed; JSON would escape them in the manifest and the restore stops
  on escapes). Same as ops-library's `mastodon_restore` (`219146f0`,
  recorded in the drift manifest).

- `services.unifi` removal: beyond the role, a purge of
  `mongodb_tool_packages` (`mongodb-database-tools`, `mongodb-mongosh`,
  `mongodb-org-database-tools-extra`, dependencies of `mongodb-org` the
  role's list misses; with `remove_packages`, only the ones dpkg knows) after
  the MongoDB purge, and with `delete_data` too the removal of
  `mongodb_state_dirs` (`/var/lib/mongodb`, `/var/log/mongodb`), which the
  purge leaves, once the packages are gone. The removal on macmini on
  2026-11-05 left exactly these behind.

- `services.minecraft_java` removal: beyond the role, the user's crontab file
  (`/var/spool/cron/crontabs/<user>`) goes after `userdel`; the cron job
  removal leaves it empty and `userdel` keeps it.

- `services.paperless`: the removal (`remove_paperless`) deletes the scanner
  inbox's own `/etc/fstab` bind line (`/mnt/cryptdata/paperless/consume
  /srv/sftp-scanner/inbox none bind 0 0` on macmini, derived from
  `external_storage_root` and `sftp_chroot_dir`) right after unmounting the
  inbox, with `remove_sftp_chroot`. The role left it, and without `nofail` it
  failed the next boot once its directories were gone. Only a line with
  exactly these fields goes; every other line stays byte for byte, the rewrite
  is atomic and keeps owner and mode, and the plan lists the step only while
  the line is there. New host helper `files/scanner_fstab_absent.py`.

- `services.daybook_operations_api`: the rsync source sync excludes
  `*.egg-info`. The frozen `uv sync` (the role's and the port's) installs the
  project editable and writes `src/daybook.egg-info` into the site; the sync's
  `--delete` removed it whenever it was there, so a repeat after a `uv sync`
  that wrote it (seen right after an Ansible deploy) planned "Sync exact
  Operations API source" and with it the dependency sync and both restarts.
  The role's own excludes are unchanged (`SOURCE_EXCLUDES`); the addition is
  `BUILD_METADATA`, as in `services.opsgate`.

- `services._echoport_runner.registration`: class B part 2, the deploy-user
  runners whose playbook writes its Echoport target (ops-control's
  django-chat-staging-db, ggs-lennestrasse-staging-db, mastodon-production-db,
  marina-production and gotosocial entries). `DeployRunnerRegistration` gains
  `target` (task `target`: the playbook's own target script, with the token
  step and `register_deploy_runner(..., token_user=...)`), `ssh_key_public`
  (false: the private key only; `DeployKey.public` may then be `None`),
  `template_markers` and `min_pg_restore_major` (task `pg_restore`, a
  read-only check after the packages). New kept target scripts
  `files/targets/mastodon_production_db.py`, `marina_production.py` and
  `gotosocial.py`; django-chat's and ggs-lennestrasse's equal
  `service_owned.py`. A missing token user, a public key the playbook does
  not install, and a target bucket other than the access's refuse while
  planning, as does an installed pg_restore that is too old while the
  packages are already installed; the config refuses a `pg_restore` task
  before `packages` and a `target` task before `runner`. Where a
  playbook's script saves on every run (gotosocial, django-chat,
  ggs-lennestrasse), a converged row now gets no save (`updated_at` stays).

- `services._echoport_runner`: the class B parts of a register playbook
  (design note §3.4, decision D4), for ops-control's mail-db, postfixadmin
  and graphyard runner entries. `RunnerRegistration` gains
  `template_markers` (the playbooks' "Require the ... runner in the
  ops-library checkout", checked against the vendored template),
  `credential_files` (`CredentialFile`: a playbook's `copy: content:` text
  rendered as Ansible renders a module argument, written with `secret_file`
  after the object-store access; postfixadmin's database login), `target`
  (the playbook's own target script through `target.upsert_runner_target` or
  `target.token_and_target`, after the runner) and `nyxmon` (new
  `nyxmon.NyxmonScript`: a playbook's own Nyxmon check script with a check
  mode that opens the database read only, skipped without a Nyxmon database
  as the playbook skips it). `install_registration`/`register_runner` take
  `token_user` and `credentials` and refuse, while planning, a token target
  without a user and missing or extra credentials. The kept scripts are in
  `files/targets` (`service_owned`, shared by the playbooks whose scripts
  differ only in their values; `postfixadmin`; `graphyard`) and
  `files/nyxmon/graphyard.py`, each the playbook's text with its values read
  from `VALUES` and the issued token from `SERVICE_TOKEN`; ops-control's
  tests compare them with the playbooks. Where a playbook's script saves on
  every run (mail-db, graphyard), the check makes a converged row get no
  save, so its `updated_at` stays and Echoport's `full_clean` is skipped on
  that run; graphyard's script has no reactivation guard, so a run still
  reactivates a paused graphyard target, as the playbook does. No script
  writes `storage_alias`. `render.render_text` and
  `render.text_names` render and inspect such inline texts. Tests:
  `tests/test_echoport_runner_classb.py` (with `ECHOPORT_PATH`, also against
  Echoport's own models).

- `services._echoport_runner.registration`: `DeployRunnerRegistration` and
  `register_deploy_runner`, the register playbook of a runner that runs as the
  deploy user (design note classes A2 and A3: homepage-staging,
  python-podcast-staging, marina-staging, homepage-production-db,
  python-podcast-production-db, homepage-media, python-podcast-media). It runs
  the playbook's parts in the playbook's own order (`tasks`): the deploy
  user's SSH directory and key pair (`secret_file`, `deploy 0600` and
  `0644`), the known hosts and their ownership (`deploy:deploy 0644`), the
  `mc` check, the packages, the target's scoped MinIO account and the deploy
  user's `mc` alias (the media runners: the account only, no alias), the work
  dir (`access.work_dir`), the media runner's credentials file
  (`root:deploy 0640` in a `root:deploy 0750` directory that is not `/` or a
  top-level one, the playbooks' `copy` content byte for byte) and the runner
  with the `fastdeploy -> deploy` rule only. The source bucket of a media
  runner comes with its credentials (from the service's secrets) and must be
  an S3 bucket name. The config
  refuses a `run_as` rule, an access or work dir of another user, a target
  without its scoped account (the media playbooks' fallback to the MinIO root
  credentials stays with the playbook), template variables (`*_work_dir`,
  `*_work_mount`, `*_credentials_file`, `*_minio_url`, `*_default_bucket`)
  that differ from what the registration provisions (a left-out one with the
  template's default, which the runner then gets; one without a default
  refuses), a source bucket variable the template does not read, a media
  template without
  `--no-check-dest`, and a task list that names a part twice or leaves one out.
  A converged host plans no mutating operation; a media runner plans the
  MinIO user upsert on every run (no alias proves its secret current, as in
  the role).
- `services._echoport_runner.access`: `known_hosts_entries` applies several
  names to one known_hosts file as consecutive `known_hosts` tasks do, each
  to the file the previous one left (the host's `ssh-keygen -F` answers move
  past a replaced line), in one upload; every key is resolved before the file
  is touched, and with several names a file without a final newline refuses
  when it would change (one name appends as the module does). A controller
  `ssh-keyscan` that hangs past 60 s or cannot run refuses cleanly (a
  `DeployError`, nothing written) instead of raising.
  `require_mc` is the `mc` check on its own.

- `services._echoport_runner.registration`: `RunnerRegistration` and
  `register_runner`, a same-host runner's register playbook as one deploy
  (design note class A1: the runner runs as root on macmini). It installs the
  playbook's packages (no cache update), refuses while planning when `mc` is
  missing, sets up the target's scoped MinIO account and root's `mc` alias
  (`access.minio_access`), and installs the runner (`install_runner`). The
  config refuses a template that is no vendored runner or lacks
  `_work_dir.py.j2`, a runner not running as root, a target without its
  scoped account (root's shared alias is retired) and template variables that
  name another alias, `mc` or bucket than the access. The playbooks' ops-library
  version assert is not ported: the templates are vendored and the drift test
  pins ops-library. homeassistant's `health_forwarded_for` is the host's
  `ansible_default_ipv4.address` (the source address of
  `ip -4 route get 8.8.8.8`, read while planning as the playbook reads the
  gathered fact; design note §3.3 proposed a config value checked against the
  fact instead), else Ansible's fallback `192.168.0.1`. The
  first callers are ops-control's runner entries.

- `services.mastodon`: the restore refuses an archive whose `media/` holds no
  files (only directories or nothing) before anything stops, unless
  `MastodonRestoreConfig.empty_media_confirmed` (default `False`; ops-control
  sets it from `MASTODON_RESTORE_EMPTY_MEDIA_CONFIRMED=true`). A backup taken
  with `include_media` off still contains an empty `media/`, and restoring it
  ran `rsync --delete` over the live media, emptied it and reported success
  (only the pre-restore media snapshot kept the files). Same guard as
  ops-library's `mastodon_restore` (`mastodon_restore_empty_media_confirmed`,
  ops-library `d632a0e5`, recorded in the drift manifest). A dry run reports `media=EMPTY` and that a
  restore would refuse it. Archives without `media/` and non-local storage are
  unchanged.

- `services.fastdeploy`: the restore's `retired_entries` and
  `retired_sudoers` also name the `fastdeploy_register_service` deployment
  runners that ops-control retired (`fastdeploy`, `nyxmon`, `test_dummy` and
  their `fastdeploy_<service>` sudoers files), as the `fastdeploy_restore`
  role does since ops-library `89107b6c` (recorded in the drift manifest).
  A restore of an older archive no longer brings them back.

- `services._echoport_runner`, the generic parts of the Echoport backup
  runners: `RunnerConfig`/`deploy_runner`, the port of
  ops-library's `fastdeploy_runner` role (root-owned script chain refused
  while planning when unsafe, `config.json` byte for byte, sudoers through
  `visudo`, `syncservices` only when `config.json` or FastDeploy's stored
  service differs, legacy copies removed after it); the role
  `echoport_backup`'s runner templates, vendored and rendered as Ansible
  renders them (without heis-production and villakunterbunt-staging);
  `access.minio_access`, `access.work_dir` and `access.known_host`, the ports
  of ops-control's `backup_minio_account.yml`, `backup_work_dir.yml` and
  `deploy_known_host_ed25519.yml`; and `target`, a register playbook's own
  Echoport target script run with a check mode (`unchanged`, `pending` or the
  playbook's refusal, nothing written) and the FastDeploy service token piped
  into it. The `nyxmon_check`, `deploy_ssh_key` and `credential_file` parts of
  the design note come with the runner slices that use them. Parity fixtures
  rendered by `ansible-playbook`
  (`tests/parity/echoport_runner`); the drift manifest now records
  `fastdeploy_runner`, `echoport_backup` and `minio_backup` (ops-library
  `44a532ba`; `echoport_backup` at `89107b6c`, whose `fastdeploy_backup.py.j2`
  also skips the retired FastDeploy deployment runners on restore) and checks
  the vendored templates.

- `services.paperless`: `PaperlessBackupConfig`/`deploy_paperless_backup` and
  `PaperlessRestoreConfig`/`deploy_paperless_restore`, the ports of the
  `paperless_backup` and `paperless_restore` roles (ops-library `44a532ba`,
  recorded in the drift manifest): the role's snapshot layout, exporter,
  `pg_dump` with a private passfile and private-temp archive; the restore's
  validate/prepare/restore/verify phases with the pre-restore safety snapshot,
  importer fallback to the raw snapshot, database recreation and ownership
  reconciliation, and the rollback after a failed verification. Secrets on
  stdin only; root never writes through names another account controls.

- `services.postfixadmin`: `PostfixAdminBackupConfig`/`deploy_postfixadmin_backup`
  and `PostfixAdminRestoreConfig`/`deploy_postfixadmin_restore`, the ports of
  the `postfixadmin_backup` and `postfixadmin_restore` roles and the restore
  playbook's pre tasks (ops-library `44a532ba`, recorded in the drift
  manifest): one standard-library Python program on the host
  (`files/postfixadmin_lifecycle.py`), settings and the database password on
  stdin, `psql` as the mail user over localhost with PGPASSWORD only. The
  role's fail-closed `.tmp` directory, manifest, retention, validation before
  any change and the admin upsert, here in one transaction.

- `services.mastodon`: `MastodonBackupConfig`/`deploy_mastodon_backup` and
  `MastodonRestoreConfig`/`deploy_mastodon_restore`, the ports of the
  `mastodon_backup` (with `prune.yml`) and `mastodon_restore` roles
  (ops-library `44a532ba`, recorded in the drift manifest): the role's
  archive layout and `manifest.yml`, `pg_dump` with the units stopped and
  always started again, mtime retention (`retain`, `retain_all_prefixes`);
  the restore validates the dump in staging before anything stops, stops the
  units fail-closed, takes the safety dump, media snapshot and config copies,
  restores with `--single-transaction`, runs the migrations and rolls back to
  the safety copies on any later failure, leaving the services stopped. The
  password reaches the host on stdin and the tools through a private
  passfile. Archive names only; `dry_run` validates without changing
  anything; a changed Traefik route is written only while no transaction
  holds its lock. New `services.mastodon.shared.MastodonSite`, which
  `MastodonRemoveConfig` now also uses (its paths must be canonical, of
  `A-Za-z0-9._/+-` only);
  `pgpass_line` moved from the FastDeploy lifecycle script to
  `services/_lifecycle/common.sh`.

- `services.metube`, `services.jellyfin`, `services.navidrome`: backup and
  restore, the ports of `metube_backup`/`metube_restore`,
  `jellyfin_backup`/`jellyfin_restore` and `navidrome_backup`/`navidrome_restore`
  (ops-library `44a532ba`, recorded in the drift manifest with `metube_shared`
  and `navidrome_shared`): one host program each
  (`_lifecycle/files/media_lifecycle_host.py`, sharing the vendored
  `preserve.py`) with the roles' order, checks, stop/start rule,
  manifests, archive layout, fetch and mtime retention; restores keep the
  roles' pre-restore copies and stop where a step fails. Added: `required_mount`
  on the backup root, a refusal of more than one payload directory in staging,
  the Traefik route guard before a restore and again before it writes a route
  (Traefik is reloaded, or started when stopped, never restarted, as the roles
  effectively do). The Navidrome
  restore is ops-control's guarded Native recovery: `confirm` required,
  canonical paths only, its quarantine refusals and the capture of the current
  config, unit and route under `/var/lib/ops-deploy/navidrome/restored/`, with
  the archived ones kept there instead of their live paths
  ([Media backup and restore](services/media-backup-restore.md)).

- `services.archive`, `services.chesslab`: `ArchiveBackupConfig`/
  `deploy_archive_backup` and `ChesslabBackupConfig`/`deploy_chesslab_backup`,
  the ports of `playbooks/{archive,chesslab}/backup.yml`: the runner check and
  the play's shell task that runs the registered `echoport-backup` runner once
  (`services._lifecycle.echoport_runner`).

- `services._lifecycle.wagtail`: `WagtailBackupConfig`/`deploy_wagtail_backup`
  and `WagtailRestoreConfig`/`deploy_wagtail_restore`, the ports of the
  `wagtail_backup` and `wagtail_restore` roles (ops-library `44a532ba`, both
  recorded in the drift manifest with `restore_preserve_internal`) for the
  weeknotes.home lifecycle: the dump, manifest, archive, fetch and mtime
  retention of the backup; the restore's validation, dry run, pre-restore
  copy, verified safety dump, transactional replacement and safety-dump
  recovery, in one host program with the passwords on stdin. ops-library's
  `preserve.py` is the shared copy in `_lifecycle/files/preserve.py`.
  Added: a missing site directory is refused before any unit stops (the
  role stops the units first), more than one payload directory is refused,
  and the dump and restore commands keep their output like the role's `no_log`.

- `services.vaultwarden`: `VaultwardenBackupConfig`/`deploy_vaultwarden_backup`
  and `VaultwardenRestoreConfig`/`deploy_vaultwarden_restore`, the ports of the
  `vaultwarden_backup` and `vaultwarden_restore` roles (ops-library
  `44a532ba`, recorded in the drift manifest): the role's archive, optional
  age encryption, retention and fetch; the legacy restore refuses without
  `legacy_restore_confirmed`, decrypts `.age` archives in memory on the
  controller, streams the archive on stdin and keeps the role's safety
  contract (integrity check before any stop, fail-closed stop, timestamped
  safety copy, rollback that leaves Vaultwarden stopped, staging always
  removed). Archive names only; a dry run uploads nothing.

- `services.snappymail`: `SnappyMailBackupConfig`/`deploy_snappymail_backup`
  and `SnappyMailRestoreConfig`/`deploy_snappymail_restore`, the ports of the
  `snappymail_backup` and `snappymail_restore` roles (ops-library `44a532ba`,
  recorded in the drift manifest): the role's archive and `<archive>.yml`,
  optional stop/start of nginx and PHP-FPM, retention by archive count (the
  manifests no longer count), validation in staging before nginx and PHP-FPM
  stop, the pre-restore copy via ops-library's `preserve.py` (vendored as
  `services/_lifecycle/files/preserve.py`, `services._lifecycle.preserve`),
  and the role's rescue rule for restarting units. Archive names only; a dry
  run runs the checks and changes nothing.

- `services.homelab`: `HomelabBackupConfig`/`deploy_homelab_backup` and
  `HomelabRestoreConfig`/`deploy_homelab_restore`, the ports of the
  `homelab_backup` and `homelab_restore` roles (ops-library `44a532ba`,
  recorded in the drift manifest): the role's archive layout and
  `metadata.yml`, hot SQLite backup with the offline fallback, slug, field,
  ops-library version and checksum checks, the pre-restore copy of the site
  (kept unless `safe_snapshot_delete` and success; no automatic rollback, as in
  the role), Django checks, integrity check and health probe. `required_mount`
  and snapshot retention as for the other backup ports. Archive names only
  (no absolute paths); a changed Traefik route is written only while no
  transaction holds its lock (checked before homelab is stopped; a lock taken
  later leaves the route and fails the restore after homelab started again).
  The restore refuses a `staging_dir` (removed first) that contains the search
  root, the site or a restored path, or lies inside the site or a restored
  path. New `services._lifecycle.canonical`: canonical path and name types
  for the backup and restore ports.

- Ports of four removal roles (ops-library `44a532ba`, recorded in the drift
  manifest and under `tests/parity/<service>/remove`), each refused without
  its confirmation before any host probe and in the role's order with its
  ignored failures:
  - `services.homelab`: `HomelabRemoveConfig`/`remove_homelab`
    (`homelab_remove`: unit, Traefik route, SQLite database, media, home and
    account; the role's pause before deleting data asks on the controller's
    terminal unless `auto_confirm` and, unlike the role's pause, refuses
    without a terminal; keeping data while the home or user goes is refused);
  - `services.mastodon`: `MastodonRemoveConfig`/`remove_mastodon`
    (`mastodon_remove` with `mastodon_shared`'s paths: the four units, env
    file, Traefik route, nginx config, logrotate entry, site directory with
    the local media under it, account and group; the nginx logs only by flag);
  - `services.mail_remove`: `MailRemoveConfig`/`remove_mail` (`mail_remove`:
    backend, relay and spam components; services, packages, config and state
    directories; Maildir/backups, vmail account and the PostgreSQL database
    and role only by flag);
  - `services.ollama`: `OllamaRemoveConfig`/`remove_ollama` (macOS
    `ollama_remove`: LaunchDaemon and plist; models, logs, user/group and the
    Homebrew package only by flag).
  `services._lifecycle.apt_purge` holds the apt module's `state: absent,
  purge: true` package selection (with its 60-second dpkg lock wait), and `service_absent(skip_missing=True)`
  skips units systemd does not know (for loops over `service_facts`).

- `services.paperless`, `services.postfixadmin`, `services.snappymail`,
  `services.vaultwarden`: ports of the `paperless_remove`,
  `postfixadmin_remove`, `snappymail_remove` and `vaultwarden_remove` roles
  (ops-library `44a532b`, recorded in the drift manifest with
  `postfixadmin_shared` and `snappymail_shared`, role files under
  `tests/parity/<service>/remove`): `PaperlessRemoveConfig`/`remove_paperless`,
  `PostfixAdminRemoveConfig`/`remove_postfixadmin`,
  `SnappyMailRemoveConfig`/`remove_snappymail` and
  `VaultwardenRemoveConfig`/`remove_vaultwarden`, each refused without
  `confirm` before any probe, with the roles' defaults, order and ignored
  failures; routes are removed behind the Traefik transaction guard. Not
  ported: PostfixAdmin's opt-in table drops, Vaultwarden's data removal (the
  playbook's `-e remove_data=true` or `-e vaultwarden_remove_data=true`) and the Traefik reload/restart handlers.
  SnappyMail never stops nginx, Traefik or PHP-FPM (the role's stops can leave
  Traefik down); nginx and PHP-FPM are reloaded after their files went.
  Vaultwarden's package purge uses `services._lifecycle.apt_purge.purge`.

- `services.daybook_operations_api`: the rsync deploy ensures the site
  directory `0700` instead of `0750`, the mode the `daybook_operations_api_deploy`
  role leaves behind (its archive-mode copy of the playbook's `0700` export
  overrides the `0750` it creates). The port's first run against the
  Ansible-deployed macmini no longer plans `Ensure Operations API site`, and the
  two tools no longer flip the mode back and forth. Git deploys keep `0750`.

- `services.echoport`: `EchoportConfig.store_aliases` (`StoreAlias(alias, url,
  verify_bucket, account)`) gives the cleanup user one more `mc` alias per
  object store next to `minio_alias`, each with its own account created
  through its provisioner (for example `rustfs` on RustFS with
  `rustfs_admin`), so callers can choose the store per backup target. Same
  secret for every account; step names of `minio_alias` unchanged. Refuses
  two aliases with one name or URL, conflicting grants in one policy file and
  aliases without `minio_account`. The default (`()`) plans exactly as before.

- `services.unifi`: `UnifiRemoveConfig` and `remove_unifi`, the port of the
  `unifi_remove` role (ops-library `d4039a71`, recorded in the drift manifest
  and under `tests/parity/unifi/remove`): its defaults (destructive flags
  opt-in as in the role), order and ignored failures; MongoDB database/user
  drops only with a `mongodb_password`, sent on stdin; package purges of the
  listed packages in any dpkg state but not-installed. Requires `confirm=True`
  before any probe. The pre-removal backup (`trigger_backup`) is not ported.

- `services.openclaw`: port of the `openclaw_deploy` and `openclaw_remove` roles
  and the private playbook's Nyxmon json-metrics checks. The role's defaults
  and `validate.yml` ship unchanged and are evaluated as Ansible does; every
  file is the role's bytes, owner and mode (numeric uid/gid 1000 for the data
  tree); the run-time steps (config patch, Doctor activation, Codex plugin,
  upgrade migrations, audio SecretRef plan, reminder cron, health, session
  reset) run the role's logic on the host with a check mode for planning.
  Parity cases computed by ansible-core 2.21 from ops-library `44a532b`; both
  roles recorded in the drift manifest. The plan-time plugin check verifies
  the plugin identity, the route is written under the Traefik transaction
  guard, and a changed `openclaw_repo_url` repoints the checkout. Not ported: the retired
  heartbeat-recovery extension and Codex v2026.9.1 backport, and the Traefik
  restart handler.

- `services.minecraft_java`: `MinecraftJavaRemoveConfig` and
  `remove_minecraft_java`, the port of the `minecraft_java_remove` role
  (ops-library `55a23d33`, recorded in the drift manifest and under
  `tests/parity/minecraft_java/remove`): stop and disable the unit, remove it,
  the `Minecraft world backup` cron job, the user's processes, `/home/minecraft`,
  the account and group and the game/RCON UFW rules, in the role's order and
  with its ignored failures. Requires `confirm_removal=True` before any probe.
  `services._lifecycle.ansible_remove` holds the `systemd`/`user`/`file`
  module semantics the Home Assistant removal had privately; Home Assistant's
  removal uses it unchanged.

- `services.rustfs`: bucket replication to a second RustFS, the successor of
  the MinIO replica path. New declarations, all off by default:
  `RustfsReplication` (one remote target plus one replication rule per
  versioned bucket: objects, overwrites, deletes, delete markers and existing
  objects; the target signs with `RustfsCredentials.replication`),
  `RustfsBucket.noncurrent_expiry_days` (the `replicated-noncurrent-expiry`
  lifecycle rule, as `configure-minio-replication.yml` sets it for MinIO), and
  `RustfsReplicationMonitor` (a heartbeat writer on the source or a lag/parity
  probe on the replica, on a timer, with the MinIO replica monitor's
  heartbeat objects, `status.json`, `lag.marker` and `parity.marker`
  contract). `bind_host` admits one IPv4 address of the host besides loopback
  (a Tailnet replica). The IAM helper refuses lifecycle or replication rules
  it does not own instead of replacing them; it now accepts the server's own
  IPv4 listen address instead of only `127.0.0.1`. Fake tests plus
  `just test-rustfs-replication <binary>`, which runs both servers from the
  pinned release binary without Docker.

- `services.native_app`: `remove_native_app(NativeAppRemoveConfig(app, confirm))`
  removes a route-only app: its Traefik route (behind the transaction guard)
  and its `/var/lib/ops-deploy/<service>` state; Traefik is not restarted and
  no secret is read. Apps with a unit, release or account are refused. For
  ops-control's `ollama_proxy` this ports the `ollama_proxy_remove` role (route
  file only), whose handler restarts Traefik after the failing reload; see
  [native_app](services/native_app.md#removal-of-a-route-only-app).
- `services.open_webui`: `deploy_open_webui_remove(OpenWebUIRemoveConfig)`
  ports the `open_webui_venv_remove` role on the shared removal helper: unit
  always, then route, env file, virtualenv, site directory, data directory
  (role default `/var/lib/open-webui`), log directory, user (`userdel
  --remove`) and group, each only with its flag (all default false). systemd is
  reloaded only after a removed unit; the role's ignored failing Traefik
  reload is not run. (Its service page went with the 2026-11-09
  retirement.)
- Both roles are recorded in the ops-library drift manifest (ops-library
  `44a532b`).

- `services.daybook_operations_api`: the Operations API deploy (typed config,
  original templates, `migrate`/`provision_operations` management, exact Git or
  rsync source, explicit enabled state), now on current main, and the new
  `lifecycle` module porting the `daybook_operations_api_backup`, `_restore` and
  `_remove` roles: the deploys call Daybook's installed `lifecycle.py` as the
  service account. Differences: an optional `required_mount` guard for backups,
  a `validate_only` restore, and a removal that reloads systemd only when it
  removed a unit. The four roles are recorded in the ops-library drift manifest
  (ops-library `44a532b`). New fake-connector tests and a systemd Docker test
  (`DAYBOOK_OPERATIONS_API_LIFECYCLE_DOCKER_IMAGE`). Echoport registration is not
  ported.

- ops-library parity drift (checked against ops-library `44a532b`):
  - `services.graphyard`: new `GraphyardConfig.require_bound_ingest_tokens`
    (default `False`), the port of ops-library `d7e0ac4`
    (`graphyard_require_bound_ingest_tokens`, 2.75.5). `True` appends
    `GRAPHYARD_REQUIRE_BOUND_INGEST_TOKENS=true` to `graphyard.env`; `False`
    writes no line, so existing env files stay byte-identical. The packaged
    and vendored `graphyard.env.j2` follow the role; a parity variant renders
    the switch on.
  - The recorded role digests of `graphyard_deploy`, `hdparm_tune` (`29b353c`,
    the boot oneshot already ported) and `minio_deploy` (`99e99fc`,
    `s3:GetObjectVersion`, already in Echoport's backup-account policy) follow
    those commits.
  - The Home Assistant Custom Conversation task capture follows `19b3fd8`,
    which runs the role's patch helper as the service user. The port already
    runs that helper with the system Python, never the service virtualenv, and
    keeps the extracted file's owner, so its behaviour is unchanged.

- `services.homeassistant`: the system-package list installs
  `libfreetype-dev` instead of `libfreetype6-dev` (as ops-library's
  `homeassistant_deploy` default does since `44a532b`). On Ubuntu 24.04 `libfreetype6-dev`
  is only a virtual package provided by `libfreetype-dev`; pyinfra's apt check
  does not resolve virtual packages, so a converged host planned
  "Install Home Assistant system packages" as a change on every dry run. The
  parity fixtures, their source digests and recorded ops-library heads follow
  `44a532b`.

- `echoport`: `MinioAccount.provisioner="rustfs_admin"` (new
  `RustfsAdminProvisioner`) creates and checks Echoport's scoped account on
  RustFS through its native admin API. It reuses the RustFS deploy's
  `files/iam_host.py` as its library (new
  `services.rustfs.deploy.iam_client_command`, no second SigV4 client) and
  reads the root credentials from RustFS's environment file on the host
  (`MinioAccount.rustfs_env_file`, default `/etc/default/rustfs`); the
  controller never sees them. Same steps and stdin-only secret as `mc_admin`;
  a disabled user refuses. `mc_admin` stays the default and its commands are
  unchanged (the require step is now named from the provisioner, unchanged
  text for MinIO). New Docker test against RustFS 1.0.4
  (`just test-echoport-rustfs`). See
  [Other S3 stores](services/echoport.md#other-s3-stores).

- `services.vibe_coding`: commands that run as the user start in `/`. sudo
  kept root's working directory `/root`, which the user cannot read, so the
  first live run failed at the chezmoi step with `chezmoi: stat .: permission
  denied`; Ansible's become runs its modules from a directory the user can
  read.

- `infra.hd_idle` (new): idle spindown with the distribution's `hd-idle`
  daemon for drives that ignore the ATA standby timer (fractal's WD120EFGX).
  Installs the package, writes `HD_IDLE_OPTS` to `/etc/default/hd-idle`
  (global `-i 0`, then `-a <by-id link> -i <seconds>` per disk) and a unit
  drop-in that pins that `EnvironmentFile=` and orders the daemon after the
  disks' by-id device units, then enables and starts `hd-idle.service`
  (restart only on a config change). Disks must be whole-disk
  `/dev/disk/by-id/` links. hd-idle reads only `/proc/diskstats` and sends one
  STOP UNIT (libata: STANDBY IMMEDIATE) per idle period; starting it touches no
  disk (`docs/services/fractal_storage_services.md`).

- `services.vibe_coding`: the chezmoi step and its planning probe run
  `chezmoi status` and `chezmoi apply --force` with `--exclude=externals`, as
  ops-library's `vibe_coding_deploy` now does. The dotfiles pull
  `projects/agent-stuff` as a git-repo external over SSH and the user has no
  GitHub key and no forwarded agent during a deploy, so the apply failed with
  `Permission denied (publickey)`; with the externals in the probe's status, a
  host would also never converge. The next interactive `chezmoi update` as the
  user fetches them.

- `base.ip_options_drop` (new, pyinfra only): a temporary kernel-bug
  mitigation that drops IPv4 TCP packets carrying IP options (IHL > 5) before
  conntrack, for flaws such as CVE-2026-98432 (a use-after-free on the IPv4
  TCP handshake path triggered by SYNs with options). It installs
  `/etc/ops-deploy/ip-options-drop.nft` (its own table `ip ip_options_drop`,
  prerouting priority -300, `meta l4proto tcp ip hdrlength gt 5 counter
  drop`, replaced atomically without touching other tables) and the enabled
  oneshot `ip-options-drop.service`, which loads it at boot after
  `nftables.service` and again when that unit restarts or reloads. A deploy
  starts or reloads the unit only when something changed or the loaded table
  is missing or differs; the plan logs the table's state and drop counter,
  and `nft -c` checks the ruleset against the running kernel before any
  change. `state="absent"` disables and stops the unit, removes both files
  and deletes the table. Fake-connector tests plus a real systemd/nftables
  Docker test (skipped without its fixture; `docs/base.md`).

- `base.ssh_authorized_key_entries`: `allow_empty_present` (default `False`)
  allows an empty `present` set, for an account that is meant to keep no
  managed key (ops-control `user_keys` removes retired login keys without a
  replacement). Only the `absent` keys are removed and every other line stays;
  a missing file stays missing and no `.ssh` is created. Without the flag an
  empty `present` is refused as before.

- `services.homeassistant`: a dry run lists only real changes. The normal
  deploy deferred its Python, virtualenv, application, extras and configuration
  inspections unconditionally, so `--dry` reported every one of them (and a
  conditional Matter restart) as a change on a converged host. It now runs the
  same read-only host checks while planning and defers only while the account,
  a layout directory or (for the Python steps) UV is planned to change;
  `pyinfra -y` keeps the old deferral, and execution is unchanged. Templates
  are compared on the host by SHA-256 while planning, so no `secrets.yaml`
  body is sent; extra packages are checked by a read-only metadata probe;
  the package-list refresh and desired-state daemon reload are left out of
  the plan; read-only checks plan no change; the API-dependent area,
  conversation and pipeline steps are listed as conditional; handlers are
  listed only when a trigger is planned to change. The notification callbacks
  report planned results before execution instead of raising. The test
  harness's `OpResult.planned` and `DeployRun.planned_changes` /
  `planned_conditional` show what a dry run lists.

- `os_lifecycle`: with `unattended_upgrades`, a new warning rule
  `uu.last_result != "error"` flags a last unattended-upgrades run that
  logged an `ERROR` (a failed install, which still refreshes the stamp behind
  `uu.last_success_*`). It clears with the next run that logs none; a host
  without a logged run (`null`) and a run with nothing to do do not warn. The
  report is unchanged. The status script's `uu` docstring no longer claims
  the stamp marks a successful run, and the rule tests evaluate `null` as
  Nyxmon does (a missing path fails, `null` passes `!=`).

- `infra.hdparm_tune` applies the policy at every boot, a port of ops-library
  `29b353c4`. Ubuntu's udev hook skips `-B` and `-S` from `/etc/hdparm.conf`
  for disks without `ID_ATA_FEATURE_SET_APM=1`, so fractal's WD120EFGX disks
  came back from each reboot with APM 128 and no standby timer. The deploy now
  installs `/usr/local/sbin/hdparm-tune-apply` and `hdparm-tune.service`
  (oneshot) and enables the unit without starting it, so it wakes no disk.
  New `HdparmTuneConfig` fields `apply_on_boot` (default true; false or no
  devices disables and removes unit and script), `boot_service_name`,
  `boot_script_path` and `boot_device_wait_sec`. The docs note that these drives
  ignore the standby timer; only `hdparm -y` spins them down.

- `services.homeassistant`: optional pinned GPS Timeline integration
  (`gps_timeline`, 0.1.0-beta.3) and Location Timeline Card (`timeline_card`,
  1.9.3), both off by default. Each download is checked against its sha256
  before anything is replaced; the integration installs only
  `custom_components/gps_timeline` (owner `homeassistant`), the card is
  `config/www/timeline_card.js` (`www/` 0755). Home Assistant restarts only
  when one of them changed; a repeat run changes nothing. The deploy never
  touches the integration's data directory `config/gps_timeline` or
  `configuration.yaml`/`automations.yaml`/`scripts.yaml`. The backup
  (`HomeAssistantBackupConfig.config_sqlite_databases`, default
  `gps_timeline/gps_timeline.db`) copies that database with `sqlite3 .backup`
  and leaves its live file and `-wal`/`-shm`/`-journal` out of the rsync, like
  the recorder database; a restore puts it back with the config directory.
  The Home Assistant parity fixtures follow ops-library ef0bc58 (the same
  options in `homeassistant_deploy`).

- docs: `os_lifecycle`'s `uu.last_success_*` is described correctly. The
  `unattended-upgrades-stamp` it reads is written by `unattended-upgrade`
  itself, not `apt.systemd.daily`, and also after a run whose install failed
  (and after a `--dry-run`); only an early abort leaves it alone. A failed
  install shows as `last_result: error`. No code change.

- Add `services.vibe_coding`, a port of the `vibe_coding_deploy` role: the
  locked coding user, `~/.ssh`, shell_basics, chezmoi from a controller-side
  `git bundle` of the dotfiles (no forwarded agent on the host), the GitHub
  CLI login through `secret_file`, Node.js, Neovim, lazygit, rustup, per-user
  npm tools, zellij and the sshd `Match User` block, installed only after
  `sshd -t` and an unchanged effective configuration for root, rolled back
  when the check or the reload fails. A host the role converged sees no
  change; docs/services/vibe_coding.md has the task-by-task parity table and
  the differences. `deploy_shell_basics` takes `user_planned` for a user an
  earlier operation of the same deploy creates.

- Add `services.homeassistant` backup and restore (`deploy_homeassistant_backup`,
  `deploy_homeassistant_restore`), ports of the `homeassistant_backup` and
  `homeassistant_restore` roles with valid metadata YAML, rollback after a failed
  file copy as well as after a failed start, no reset of an existing account's
  shell, a rollback of everything the restore overwrote, no SQLite sidecars next
  to the `.backup` copy, and the Traefik transaction guard. Export the removal
  API from the package. Route removal and a changed route write of the deploy now
  wait for no Traefik transaction.

- Update Home Assistant's Custom Conversation default to 1.7.0 for current HA
  options compatibility; preserve old explicit pins, verified default instructions
  and real schema defaults versus explicit empty ignored-intent lists. Apply the
  original source-bound selector fix for the exact archive and include its public
  patch identity/file hash in convergence.

- Complete the owned Home Assistant existing-host HTTP baseline through the
  original explicit confirmation API after reachability/onboarding and exact
  synthetic pending-state admission. Retain finite before/after/effect evidence,
  refuse drift, and restore the complete current+upgrade matrix with published
  Notifier peers. Production roles, runtime and inventory behavior are unchanged.

- Add a bounded current-only Home Assistant HTTP trial-state diagnostic after
  original bootstrap and user/token onboarding. It reads only `http/config`,
  exports finite metadata, and stops before selected/typed phases without
  promoting settings or changing readiness. Retain the exit100/303second failure
  and distinguish source-reproduced HTTP rollback from unobserved native state.

- Add an owned current00–34 Home Assistant voice-fault diagnostic with bounded
  systemd/cgroup exit evidence and unchanged production, limits and comparisons.

- New service `services.rustfs` (`RustfsConfig`, `RustfsCredentials`,
  `deploy_rustfs`): pinned RustFS 1.0.4 (x86_64 and aarch64 musl release
  archives and binaries verified by sha256), own `rustfs` user, data root on a
  required mount (refused before any change when the mount is absent or the
  data holds foreign-owned files), S3 API on loopback port 9020 only with the
  console, alternate protocols and update check off, readiness check, optional
  internal-only Traefik route, and declarative buckets (versioning), named
  policies and exact identities through a standard-library SigV4 helper on the
  native admin API. Repeats change nothing. New container fixture in
  `tests/integration/rustfs/`. The MinIO service is unchanged.

- `echoport`: the scoped account's policy also allows `s3:GetObjectVersion`
  (ops-library `minio_deploy` template, kept byte-identical): `mc cp` downloads
  a pinned version, which RustFS checks against `GetObjectVersion`. The
  account's policy reads as `differs` once and is rewritten on the next
  deploy. Account provisioning goes through the new `AccountProvisioner`
  interface; `MinioAccount.provisioner` (`mc_admin`, the only implementation)
  selects it, so a RustFS implementation can follow without touching the
  deploy flow. Commands and their order are unchanged. See
  [Other S3 stores](services/echoport.md#other-s3-stores).

- `nyxmon`: `notify_warning_delivery` and `warning_digest_on_calendar` (port of
  ops-library 2.75.4). With `digest` (Rust agent 0.1.2), warnings send nothing
  and `nyxmon-warning-digest.timer` reports all open warnings in one silent
  message, Mondays at 09:00; `individual` (default) stops the timer and removes
  its units. Removal takes the timer as well. The new `.env` line restarts both
  units once on the next deploy.

- `services.software_live`: retire the Python collector (port of the ops-library
  `rust/software-live/PLAN.md` S12 change, after the 7-day soak of the Rust port on all
  four hosts). The base units run the pinned release `releases/<version>/software-live`
  directly; `impl` accepts only `"rust"` and `rust_version` is required, both checked
  before any operation, as are invalid release inputs (the Python rollback path and its
  "fail after rollback" refusals are gone). A deploy removes the `impl.conf` drop-ins of
  earlier deploys (their directories only when empty) after the candidate validated and
  before the base units are rewritten, in one reload and restart, and removes the
  deployed `software_live.py` and `__pycache__` once the release is verified, before the
  pins. Only `nyxmon_checks.py` is installed and it no longer triggers an endpoint
  restart or a collection. `python3-apt` is dropped from the default `packages` (not
  uninstalled). The Python program moves to `tests/parity/software_live/` as the test
  oracle; templates and parity renders follow the ops-library S12 role, and the native
  harness gains an S12 upgrade phase.

- New base deploy `ssh_authorized_key_entries`
  (`SshAuthorizedKeyEntriesConfig`, `deploy_ssh_authorized_key_entries`): adds
  or updates `present` keys and removes `absent` keys in a user's
  `authorized_keys`, matched by key material, and keeps every other line byte
  for byte (forced-command keys, comments, header, CRLF). `user`, `group` and
  `home` are explicit, so macOS accounts (`/Users/<user>` with `staff`,
  `/var/root` with `wheel`) work. Atomic write through `secret_file`, 0600 and
  `.ssh` 0700; an empty `present` set is refused. Lock-out proof and the deploy
  lock are the caller's job. `ssh_authorized_keys` (whole file) is unchanged.

- `services.minio.user_retirement`: the before/after comparison ignores the order
  of values inside a policy's `Condition`, which the server varies between reads. A
  production run removed its user and then failed with "state outside the listed
  users changed" on such a read. A real `Condition` change still fails. The normal
  deployment's shared `normalized()` was unchanged by that retirement fix; it now
  also ignores Condition string-list order and scalar/one-element-list spelling,
  as described in the general policy comparison entry above.

- Add `services.minio.user_retirement`, an explicit maintenance operation that
  removes listed MinIO users, proves them absent and changes nothing else. It
  refuses empty or invalid lists, protected names, an unhealthy admin alias and
  users in groups or with service accounts; a repeat run makes no managed change.
  It is not part of the normal MinIO deployment. New real-server container harness
  in `tests/integration/minio/user_retirement/`.

- `infra.redis_install` with `add_official_repo` (via `apt_repository(...,
  dearmor=True)`): the keyring check no longer reads the keyring's first bytes
  back as a fact. A dearmored keyring starts with byte 0x99, which pyinfra
  cannot decode as text, so each run with the keyring in place logged a
  `UnicodeDecodeError` traceback and the check decided on empty output. The
  host now prints one word (`missing`, `armored`, `binary`, `other`) and the
  key is replaced unless it is `binary`; empty files and files that are no
  OpenPGP key are now repaired too. A converged host with a valid keyring
  still changes nothing. Other apt keys (Docker, PostgreSQL, Vector, Jellyfin,
  Tailscale) never read key bytes back and are unchanged.

- `infra.smartd`: per-device `temp_diff`/`temp_info`/`temp_crit` on
  `SmartdDevice` override the role-wide smartd `-W` thresholds for that device
  (port of the ops-library smartd role's per-device `smartd_temp_*` keys; the
  vendored template and parity digests follow it). Devices without overrides
  render the same `-W` line; the rendered file gains a two-line header comment.

- Add the original shared Daybook notifier endpoint installer with bounded private
  stdin, fixed forced-command authorization, compile-only source validation and
  additive administrator-key preservation. Existing semantically exact config
  and authorization retain their bytes and metadata; repeats perform genuine
  managed validation without sending or importing application code.

- Prepare protected original Home Assistant task callbacks and stage-specific custom UV trust lookup; qualification remains separate.

- Preserve original OTBR ternary/template truthiness for eight explicitly
  retained raw flags while keeping original boolean task conditions separate.
  Native boolean/default inputs retain identical build, record and template
  bytes; command handlers and hardware policy are unchanged.

- Add the original dedicated voice-memo prefix reader installer, preserving exact
  ownership, prefix policy, disabled/foreign/drift refusals and managed verification
  repeats. IAM installation remains separate from application retirement and never
  activates a reviewer or silently enables an existing disabled identity.

- Add the original dedicated Daybook work-source access installer with its fixed
  read-only MinIO policy, private ownership marker and provisioning lock. Preserve
  disabled, foreign and drifted identity refusals; retain genuine managed
  verification on repeat and never provision during dry planning.

- Compose reviewed Home Assistant context/lifecycle helpers with the owned-native
  interpreter cwd/retry repair while preserving current peer resources. Prepare
  the full application matrix against the immutable original-role voice-regex
  correction; interpreter-only qualification does not qualify application or
  inventory deployment.

- Preserve existing disabled Attention production or synthetic configuration
  bytes and metadata instead of overwriting them with the fresh-install seed.
  Validate private configuration on the target, seed missing files without
  replacement, and keep credential references unopened. Unsafe or enabled
  configurations refuse installation; the original managed wheel import still
  runs on each successful converge and activation remains separate.

- Add the original OTBR source/build, agent/web and udev component with typed
  desired state, exact original templates and explicit installed-versus-resolved
  source effects. Retain moving-main forced recursive updates and original
  service/BIND/package triggers. Invalidate step success records before selected
  attempts and publish only after success so source-only setup/bootstrap failures
  remain retryable; keep the eleven original build lines and hardware policy.
  Preserve selected original APT wildcard/candidate/purge semantics with deferred
  memory-only metadata, the implicit OS dependency and normal managed commands;
  normalize relative Git origins consistently and bound option values.

- Add the original Certbot DNS/edge state backup and restore APIs, preserving
  archive privacy, internal Certbot links, retained pre-restore copies and
  mount-point preservation. Explicit validation avoids publication; the original
  renewal command and optional edge Postfix reload remain managed work.

- Extend the owned Photos/archive activation proofs without changing packaged
  deployment resources. Preserve Photos' idle calendar/strict repeat and the
  archive agent's immediate RunAtLoad/managed repeat behavior. Disarm archive
  data commands with an attested fixture proxy; qualify installed control-class
  rescue and partial cleanup independently of real inventory/data execution.

- Add the separate original fresh-apply-bound Weeknotes timer activation rail,
  preserving retirement/confirmation, exact epoch/proof/artifact admission,
  disabled/unloaded precondition and no-kickstart enable/bootstrap. Keep private
  hashes in the target process and report post-enable failures distinctly.
  Re-qualify the existing identity rail after its callback extension; inert
  mechanism proof grants no actual application or inventory qualification.

- Add the explicit original Weeknotes identity operator rail as managed app
  work, with exact installed-code/Main/intent admission and original apply
  confirmation. Preserve no-replace seed and verify-before-root-proof behavior;
  no source installation, timer activation or actual post/data qualification.

- Port the original exact-label Weeknotes system schedule emergency disable.
  Preserve its conditional disable/bootout shell, root connection and data
  retention. This controls only the retired LaunchDaemon, never the independent
  operations supervisor source or any identity/application work.

- Extend explicit Daybook controls with the original Inbox two-lane emergency
  disable: both persistent overrides precede either bootout, and both lanes
  must be proven disabled/unloaded. No application, source, credentials or state
  body is read; the runtime installer and default service routes are unchanged.

- Add explicit fixed-label Photos/archive disable and confirmed attention plist
  removal components, preserving original connections, cleanup attempts and data
  retention. Source/native mechanism qualification remains separate from real
  inventory operator execution.

- `daybook_photos_archive_sync`: add the original direct-owner, single-writer
  archive installation with exact Main bundle admission, clean/interrupted Git
  convergence, pinned user Python and managed console smoke. Preserve all 35
  defaults/two dormant templates, disabled-first label state and data paths.
  Source/owned mechanism proof remains separate from inventory/activation.

- `os_lifecycle` and `unattended_upgrades` (refresh on current main, with the
  two entries further down): `UnattendedUpgradesConfig.debian_stable_updates`
  (Debian only, needs `debian_point_releases`) adds the
  `origin=Debian,codename=${distro_codename}-updates,label=Debian` origin,
  derived from the codename. The report's `os.releases_behind` now also takes
  the Debian archive's own suite (`os.archive_suite`: the Release file of the
  host's codename says `oldstable` from the next release's day on), with
  `os.releases_behind_data` for the lifecycle data alone; `apt` gains
  `pending_third_party_count`, `pending_third_party_max_age_hours` and
  `pending_third_party` (updates from origins outside the distribution, such
  as Vector's repository, which unattended-upgrades never takes; aged in the
  existing first-seen file). Rules: `track_latest_stable` warns from the day a
  newer stable cycle is released (`os.releases_behind` above 0, or unknown)
  instead of the `upgrade_due` and `support_days_remaining` planning rules (the
  EOL rules stay); `third_party_updates` warns when a pending third-party
  update is older than `pending_third_party_warning_hours` (720, 30 days).
  Both are off by default, so existing rule lists are unchanged. The
  stale-kernel signal now reads Debian 13 kernel names (`6.12.113+deb13-amd64`;
  before, they gave `kernel_check: no-version` and never a reboot warning), and
  `releases_behind` is `null` when no source knows any released cycle.

- Add the original Photos offload component: protected root checkout and trust
  attestation, lifetime-bound canonical Main bundle, existing-identity SFTP with
  exact cleanup, GUI-owned Python environment/resources, and exact-label
  quiescence plus fail-closed optional activation. Preserve the 31 original
  variables/two templates, disabled installation, unrelated keeper and existing
  log contents. Disposable macOS proof verifies all 925 installed resources,
  actual root/GUI/SFTP first and strict repeat, Main update continuity, wrong
  interpreter rebuild, genuine failure cleanup and unrelated keeper preservation.
  Paired source/role controls remain distinct; inventory/default/activation
  qualification is separate.

- `daybook_voice_memo_attention`: add the original disabled-only wheel component, preserving the exact
  Python patch/root environment, separate GUI-owner isolated import, original
  launchd declaration and successful-wheel receipt. Application import remains
  managed repeat work; source tests are separate from native/inventory proof.
  Fresh wheel checksums also govern corrected-wheel transfer after a failed
  import in the same controller process.

- Add confirmed Navidrome, MeTube and Jellyfin removal APIs with the original
  independent flags, exact Jellyfin package purge and MeTube change-triggered
  handlers. Downloads remain retained by default; account removal keeps the
  original home-removal interaction. Named metadata failures refuse before
  mutation and already-absent repeats perform no managed operations.

- Add confirmed DNS removal and complete the source-backed Traefik restore/remove
  lifecycle APIs with literal custom paths, transaction refusal, nonmutating
  archive validation and original ACME-only/default staging semantics, including literal custom paths
  with ordinary spaces. Keep the original DDNS state guard on the raw path,
  preserving trailing-separator/dot skips before any deletion. Preserve
  original cleanup tolerance and private force/keep flag behavior. Owned native
  component evidence is separate from inventory lifecycle qualification.

- Reconcile twelve ops-library parity failures with per-role source revisions
  and documented dispositions. Backups now restrict existing archives and
  create private new archives (FastDeploy exposes `archive_mode`, default
  `0600`). Nyxmon restores deployed directory modes after rsync, removes only
  owned privacy drop-ins, and fails on disappearance of persistent database
  files. Linux uv defaults advance to `0.13.5` with matching checksums; MeTube retains
  its explicit `0.13.4` selection with matching checksums. Refresh
  Chesslab/weeknotes environment template oracles without changing their
  systemd output. See the dated parity reconciliation for scope and evidence.

- Add a targeted pyinfra upgrade for existing role-managed Mastodon 4.6.9
  installations to 4.7.4, addressing GHSA-288h-6j8h-6x5j. It takes protected
  database/config/media backups, installs the tag's Ruby and Node versions,
  separates pre- and post-deployment migrations, updates service and maintenance
  runtime paths, and checks application, streaming and migration health.

- Prepared Home Assistant protected inspections now inherit pyinfra operation,
  deploy, host and config connector settings, including sudo/su and explicit
  disable overrides, while keeping stdin/stdout hidden even in verbose mode.

- Prepared Home Assistant deployments can attach protected lazy original-template
  callbacks. Existing skipped includes and disabled ingress never invoke them;
  callback context is excluded from config repr and serialization.

- Prepare Home Assistant removal with the original confirmation, eleven selection
  flags, dependent paths, disable-before-stop order and account home-removal
  policy. Owned filesystem and fake service/account checks cover the source;
  private registration and native removal qualification remain outstanding.

- Home Assistant include template lookup now follows the original existing-file
  guard. Prepared deployments can supply protected rendered include bodies;
  skipped existing files no longer require an available controller template.

- Home Assistant prepared deployment honors the original Traefik handler selector,
  including role-qualified names, changed-template failure timing, original
  restart/udev conditions and one execution per handler-flush boundary.

- Home Assistant normal readiness now retries malformed HTTP responses within
  the original URI retry policy, while its total deadline still exits immediately.

- Prepare Home Assistant's separate UV trust-maintenance sequence, preserving
  existing-unit admission, changed-drop-in restart, HTTP health and final running
  trust verification. Private/native qualification remains separate.

- Home Assistant full prepared deployment now forwards the original include-file
  selection, retaining explicit empty/subset/order overrides and the stock six-file
  default. Arbitrary controller-template resolution remains separate work.

- Home Assistant prepared runtime preserves independent original constraint
  argv and command-string overrides, including explicit empty inputs and the
  dependency between their defaults. Security-file writes and checks remain
  independent; this source change does not claim native qualification.

- `mail_relay`: postsrsd 2.x support (Ubuntu 26.04 ships 2.0.11). With
  `srs_enabled` the deploy picks the layout by postsrsd's installed major (else
  apt's candidate; a read-only check after the install refuses a different
  major). Hosts with postsrsd 1.x installed keep their files, `tcp:` maps and
  operations byte-identical; a host still without postsrsd only gains the
  read-only candidate probe and that check.
  On 2.x it renders `/etc/postsrsd.conf` from the same inputs and the same secret
  file (addresses 1.x issued still reverse), removes the 1.x
  `/etc/default/postsrsd`, restarts postsrsd and checks a socketmap round trip
  before main.cf switches to `socketmap:unix:srs:forward`/`reverse` and Postfix
  restarts. `srs_listen_addr` and the SRS ports are refused on 2.x unless left at
  their defaults. New owned systemd fixture test against Postfix 3.10 and
  postsrsd 2.0.11 (`tests/test_mail_relay_postsrsd_docker.py`).

- `bind`: Ubuntu 26.04 and later (BIND 9.20, whose `bind9` ships
  `named.conf.root-hints` and removes `named.conf.default-zones` and the
  `db.*` builtin zone files) now include `named.conf.root-hints`, as Debian 13
  already did; before, the deploy rendered the missing `default-zones`
  include and refused (named-checkconf). When the release's file is missing
  and the other one exists in `/etc/bind`, the deploy includes that one and
  warns. A package dpkg has unpacked but not configured (a release upgrade
  leaves `bind9` half-configured) is no longer reinstalled before the
  configuration, so the deploy repairs it and `dpkg --configure -a` completes.
  Ubuntu 24.04, Debian 12 and Debian 13 render byte-identical files, and
  hosts with installed or absent packages plan the same operations.
  `docs/bind.md` describes the in-place release upgrade.

- `mastodon`: rebuild native gems after an OS/ABI change. For an otherwise
  current bundle the inspection runs one read-only `ldd` pass (as the service
  user) over the installed native extensions; locked gems that link a missing
  shared library (such as `charlock_holmes` after the libicu soname bump of a
  release upgrade, which `bundle check` does not notice) get `bundle pristine`
  after `bundle install`, with a fail-closed `ldd` re-check before the bundle
  marker is written. The bundle key is unchanged and healthy bundles report no
  missing library, so existing hosts do not rebuild.

- `redis_install`: new optional `package_version` (a Debian version such as
  `6:7.4.12-1rl1~noble1`) installs `redis-server` (`package_name`) and
  `redis-tools` at exactly that version (upgrade or downgrade), pins both in
  `/etc/apt/preferences.d/redis` (`preferences_path`, priority 1001) so apt
  upgrades keep them, refreshes the apt cache before a version change or after
  the repository file changed, restores the data, log and config directory
  owners and modes the packages' maintainer scripts reset during the change, and
  restarts a server that still runs the replaced binary (a `policy-rc.d` can
  refuse the package's own restart), so a second run is converged. Default
  `None`: every existing configuration plans byte-identical operations and
  commands (differential over 3,072 fake-host scenarios against the previous
  code).

- Prepared Home Assistant inventory network input now follows the original
  metadata-only default-route lookup, preserving explicit addresses and absent
  route semantics without selecting the SSH transport address.

- Correct prepared Home Assistant interpreter discovery to run from the selected
  service home, avoiding an unrelated inaccessible controller virtualenv. Preserve
  the reviewed connector context and account for post-install lookup failure
  through a yielded SDK callback. Retain successful install change history across
  SDK retries for the original HA/Matter restart notifications. Retain the frozen negative source and prepare
  bounded original-command/UV/SDK repair controls; native repair and full Home
  Assistant application/private workflow qualification remain pending.

- Preserve partial Home Assistant native failure evidence and prepare a bounded
  interpreter-only UV/Python/actual-SDK diagnostic before another application
  replay. Compare the unchanged lookup with the reviewed protected transport,
  retain failure accounting and public command context, and correct the matrix
  summary's duplicate module identity. All971 production resources are unchanged;
  this source preparation does not qualify application or inventory behavior.
  This revision requires explicit `fixture_cases='["current"]'`, not the
  published workflow's current+upgrade default. The install probe only reaches
  post-install lookup when its initial lookup fails.

- Correct the owned existing-host Matter fixture OS baseline with Ubuntu
  `libnl-route-3-200`, following the captured original CHIP native-loader failure
  in run41134898722. Add bounded installed-wheel/native-load provenance before
  unchanged readiness, then restore the original current/upgrade matrix entry
  with that gate before selected/typed phases. This is fixture source, with corrected native execution
  pending separate authorization; original role and all 971 production resources
  remain unchanged and pristine installation is outside this baseline.

- Add bounded owned Matter startup diagnostics and stable unit/port readiness
  after the original Home Assistant bootstrap. This frozen guest entry runs only
  the current prerequisite diagnostic, not the application matrix. Preserve both
  failed run41017001167 cases and strict no-mutation comparisons; production
  resources are unchanged. The later single diagnostic identified the missing
  native-library prerequisite documented above.

- Correct the declared existing-host Home Assistant native fixture baseline by
  pre-provisioning Python, the pip-seeded venv and selected HA package, then
  initializing its original Matter dependency closure before
  the unchanged original role. Retain failed bootstrap evidence; no successful
  native qualification or automatic replay is claimed. Original phase00 creation/
  install paths are not covered by this existing-host baseline.

- The owned Home Assistant native guest now exports its exact original-library
  checkout and verifies that revision before the harness, with `OPS_DEPLOY_PATH`
  explicitly unset. Runtime and matrix scope are unchanged.

- Prepare an owned Home Assistant current/upgrade application matrix with exact
  installed-artifact proof, real onboarding/canaries and synthetic loopback peers.
  This is fixture source only; no native, inventory or physical-device success
  is claimed before actual execution and complete receipts.

- Prepare full Home Assistant normal-role composition with original selected
  integrations, legacy retirement, trust checks, active canaries and consumed
  handler notifications. Full owned application/native qualification is pending;
  managed refresh/resolution/reload work is retained, not labelled a zero repeat.

- Compose prepared Home Assistant pipeline selection, conditional readiness,
  service-user STT wait and protected protocol operations with API-free planning
  and drift-only writes; retain original voice/list differences and partial errors.
  Bind result state to one host and account for inspect transport loss per host.

- Wire prepared Home Assistant area readiness and protocol into execution-time
  pyinfra operations, retaining API-free planning, drift-only updates, strict
  counter privacy and honest failed-response uncertainty.

- Prepare Home Assistant's optional Custom Conversation installer with original
  pinned archive/stamp and selected GNU tar semantics. Verify downloads before
  replacement, retain original metadata-only behavior and partial extraction
  failures, and defer handler notifications to full deployment composition.

- Prepare Home Assistant's optional Custom Conversation protocol with original
  config-flow/options/canary semantics, protected stdin/RAM-only result handling,
  bounded execution and honest partial-failure reporting. Owned synthetic
  HTTP/WebSocket and pyinfra controls cover this component; full deployment and
  native qualification remain pending.

- Prepare Home Assistant legacy conversation metadata discovery and exact-path
  removal, preserving original rebuild selection and exposing only fixed flags.
  Owned original-task comparisons retain scoped-search and partial-observation
  limits; full retirement/upgrade composition remains pending.

- Prepare standalone Home Assistant API readiness with the original retry/cache
  semantics and an execution-time cache reset after handler boundaries. No API
  calls occur during registration; no registry or configuration POST is added.

- Prepare the unchanged original Home Assistant built-in conversation helper
  with protected, execution-only canary calls and honest partial-failure state.

- Prepare Home Assistant named-storage pipeline selection with protected
  controller input/output, original discovery/default rules and no registry writes.

- Prepare Home Assistant standalone STT/TTS protocol updates while preserving
  conversation/wake/preferred fields and retaining partial-error effects.

- Prepare the Home Assistant pipeline protocol with original creation, update,
  field preservation and preferred selection; actual owned protocol controls
  retain partial effects without claiming complete role/native qualification.

- Prepare the Home Assistant area-registry protocol component with original
  field ownership/selection, protected input and explicit partial-effect counts.
  Owned WebSocket/original-script controls do not yet qualify native deployment.

- Prepare protected host-local Matter, OTBR and Wyoming integration flows with
  original entry selectors, API readiness/auth/flow semantics and honest partial
  request effects; full HA/native application qualification remains pending.

- Prepare Home Assistant's original Traefik route rendering and file writes,
  preserving the informational default handler and file-only notification.
  Native routing and complete deployment integration remain pending.

- Prepare Home Assistant managed trust drop-in writes and execution-only
  post-handler verification with original file-only notifications and no repair
  fallback; native systemd and full deployment integration remain pending.

- Compose prepared Home Assistant configuration tasks with original initial-file
  guards, protected secret handling, execution-time rechecks and replacement-only
  restart notifications; retain actual dry-plan and partial-failure evidence.

- Prepare host-local UniFi credential resolution and protected secrets-template
  insertion with original explicit/file/variable precedence; no credential export
  or fallback, and no full deployment/native qualification claim.

- Prepare the Home Assistant host-local configuration file primitive with original
  template/replace symlink and backup behavior, metadata repair, protected output
  and explicit partial-effect reporting. Full task wiring/native proof is pending.

- Prepared Home Assistant protected configuration/secrets/include rendering,
  preserving the original template bytes, defaults and path-derived SQLite URL;
  physical configuration writes and native application qualification remain pending.

- Prepare Home Assistant/Matter unit writes, original desired states and deferred
  service-handler components. Keep unconditional daemon reloads declared managed,
  original restart/enablement semantics and partial unit-install failures.

- Compose the prepared Home Assistant/Matter Python environment, records,
  ownership and application components with original deferred notification
  semantics. Preserve Matter's conditional second ownership check before install;
  native deployment and outer configuration/service wiring remain pending.

- Prepare original Home Assistant extra-package resolution as explicit managed
  execution, retaining output-bound restart notification on actual package work.
  Avoid hidden UV check-mode writes and false zero-managed/read-only claims.

- Prepare post-environment Home Assistant/Matter application installation with
  original pinned/unpinned, force, rebuild and chip-repair semantics and exact
  service-user/constraint arguments; no deployment API or native claim yet.

- Prepare Home Assistant virtualenv replacement with execution-time interpreter
  observation, original service stop/create ordering and explicit partial-failure
  behavior. This component is not yet an exported or native-qualified deploy.

- Begin the Home Assistant configuration ownership port with the original
  overwrite/include/secret guards and exact generated-block cleanup ordering.
  Preserve physical runtime path derivations and original HA/Matter units.
  Carry over separate Python/Matter replacement and install decisions, including
  legacy shared-environment stop ordering and no implicit unpinned upgrade.
  Prepare service-user status probes in separate environment/application phases,
  avoiding old application imports when its environment will be replaced.
  Prepare the unchanged original unit-trust inspection and managed drop-in
  source with synthetic status/privacy controls. Prepare the original account/
  directory/udev component with change-bound deferred handlers; no deployment
  entry point or native device qualification yet.
  Prepare the original 0.13.5 UV dependency defaults and installation gate,
  separate effective owner/group settings from the original inert user variable,
  and retain final version/help checks without changing shared UV defaults.
  Prepare original Python trust-floor preflight, constraints and fresh post-install
  verification with exact inspector/policy source parity and bytecode suppression.
  Prepare the original requested-Python install gate with execution-time queries
  before later virtualenv decisions; retain failed-install outcomes.
  Prepare descendant ownership repair with original link-target scope and
  owned Linux filesystem repeat tests; full application qualification remains open.
  This is a tested source foundation; no deployment API or inventory switch.

- `ssh_guard`: new optional `password_authentication` (`yes`/`no`) and
  `permit_root_login` (`yes`/`prohibit-password`/`forced-commands-only`/`no`)
  render `PasswordAuthentication` and `PermitRootLogin` into the same sshd
  drop-in, after the existing directives, checked with `sshd -t` and the
  `sshd -T` effective-value check (`prohibit-password` also matches the
  `without-password` OpenSSH 9.6 prints) and covered by the timed revert like
  every drop-in change. Both default to `None` (no line): the drop-in, its
  checks and the timed-revert bundle stay byte-identical for every existing
  configuration.

- Qualify the separate MinIO named-policy maintenance component in an offline
  x86 KVM guest with the exact pinned binaries:24 typed phases,10 strict
  zero-managed/zero-upload repeats and five expected failures with actual partial
  detach/removal effects retained. The original nine tagged tasks and typed
  operation agree on foreign-holder refusal after declared detachment. Normal
  deployment is unchanged; private maintenance adoption remains separate.

- Add the source-backed ordinary restore archive-upload helper with the original
  first-name/all-archives behavior, existing-root ownership/mode preservation,
  bounded transfer and explicit partial-failure identity. Owned Linux primitive
  proof is separate from production restore and private wrapper adoption.

- Qualify normal Paperless inventory adoption with the immutable905-resource
  artifact: EV-first default111 successful operations/4 managed/2 uploads,
  explicit repeat110/0/0 with strict protected-state equality. Preserve the
  first runner's expected-five count assertion (later PostgreSQL cache already
  current), separate RAM-key scope and all native failure evidence. No first
  replay, application upgrade, reindex or real document upload; lifecycle
  conversion remains separate.

- Prepare the original user-owned Daybook runtime code prerequisite with exact
  source/locked-Python predicates and original in-use replacement guards. Reuse
  checked private source transfer without changing shared Sessions behavior.
  Owned user-SSH/Python qualification passed: first4 managed/1actualSFTP,
  repeat0/0, active-current keeper preserved, in-use change refused before
  transfer, quiescent replacement3/1 and repeat0/0. Actual907-resource artifact
  and cleanup passed. Private normal-routing/inventory adoption remain separate.

- Complete owned Paperless current and3.0.4-to-3.2.1 upgrade qualification:
  50 typed phases per leg,26 strict zero-managed/zero-upload repeats per leg,
  real synthetic OCR/SFTP/search and recovery controls. Upgrade first performed
  12 managed operations/zero uploads. Exact installed artifacts and cleanup passed;
  retain original fixture recoveries, earlier failed attempts and shared-kernel/
  metadata/freshness limits. Inventory adoption is recorded separately above;
  lifecycle conversion remains tracked.

- Preserve bounded sanitized Paperless native phase progress before timeout,
  and allow an explicit upgrade-only fixture selection with a100-minute guest
  deadline. The current50-phase native matrix passed; the upgrade's earlier
  70-minute timeout and incomplete phase remain failed evidence, with no
  inventory adoption or application runtime change.

- Preserve original managed Daybook runtime health and update-check predicates,
  including intentionally disabled remote sources and real unreadable/CLI
  failures. Keep application work explicit on repeats. Add the original
  confirmed closeout action without stopping the keeper. Owned root/GUI/SSH
  health/check/closeout first/repeats and three genuine failures passed, with
  exact873 installed resources; canonical8867/521 passed on both Python versions.
  Preserve failed initial socket setup and advisory review limits; inventory
  adoption remains separate.

- Add managed Daybook runtime cutover/rollback and optional Inbox interruption
  summary components, preserving original reconciliation/start guards. Owned
  root/GUI/SSH transition/report assertions and exact817 package provenance
  passed; canonical8600/518 passed on both Python versions after a test-only
  encoded-shell classifier repair. Preserve the raw native receipt's failed-label
  omission explicitly; its status correction changes no runtime resources.
  Inventory update/lifecycle/default adoption remains separate.

- Add the original Voice Memo Inbox declaration, disabled-first component
  controller and final keeper resource composition. Keep root-source/Python
  replacement behind the original runtime/quiescence guards, preserve private
  credential comparison and logs, and use checked per-run source transfer.
  Inventory routing, runtime update and activation adoption remain separate.

- Add the original fixed-path software-estate removal as a typed lifecycle
  operation, preserving directory/file/link removal and an absent-path no-op.
  It does not restore the retired pilot or change deploy-default counts. Owned
  Ubuntu CI proved actual directory/file/link/absent first/repeat behavior;
  inventory removal was not performed. Private routing adoption remains separate.

- Keep new Tailscale namespace exports available without eagerly importing their
  Fractal endpoint model. Existing Fractal components can again initialize first
  in a fresh interpreter; direct APIs, model fields and deployment behavior are
  unchanged. Add independent-process import-order regression tests.

- Correct Daybook frozen environment checks for already installed source
  distributions on uv 0.13.5. Retain offline/no-download checks and genuine
  dependency-drift failures without executing a build or repairing the environment.
  Original managed synchronization and root/user interpreter guards are unchanged.

- Add typed Tailscale core, cached metrics, dedicated Nyxmon continuity and
  private identity lifecycle APIs. Preserve four-host normal policy, selected
  preference convergence, ordinary upstream key rotation detection and
  original endpoint resources. Use private archive handoff; correct package
  removal so default non-purge actually retains state with vendor1.104.2.
  Manual restore validates before disruption; inventory adoption stays separate.

- Add typed persistent Netplan configuration with original networkd route-guard
  and NetworkManager templates, change/health-gated activation, strict Fractal
  route verification and bounded same-connection activation/reconnect handling.
  Preserve native failures and require proven owned-job cleanup; inventory
  adoption remains separately qualified.

- Observe the protected Inbox Python with its original root-managed interpreter
  tree and uv environment; validate the root regular-copy boundary before GUI
  execution. Preserve existing user-owned uv observation semantics and the two
  original inert uv bookkeeping locks without changing their modes. Qualify the
  separate owned root mechanism and fault cases; inventory adoption stays separate.

- Prepare the checksum-bound Paperless3.2.1 API with the original dependency,
  scanner, service and template contracts, recoverable app installation and
  conditional metadata/count-based reindexing. Existing admin credentials stay
  untouched; healthy package, bind-mount and ownership steps avoid repeated
  writes. Owned native OCR/SFTP, PostgreSQL and recovery qualification passed;
  private inventory adoption remains pending. Repair missing-entire-index recovery by
  creating only the absent leaf as the service user before the upstream rebuild;
  refuse unsafe ancestors and preserve existing directory metadata. Original
  Ansible reindexing is unchanged. Preserve the original uv0.13.5 dependency
  and generic override semantics without changing shared installer defaults.
  Follow only the release's expected same-origin schema redirect and require
  final HTTP200, preserving the original readiness behavior. Skip writing Django
  system checks only in the migration status probe; actual managed migrations
  retain all checks and native repeats still require exact protected metadata.
  Preserve original recursive frontend-copy permissions and unchanged children;
  stop treating every non-executable frontend asset as drift.

- Add a separate disposable Darwin resource-mechanism fixture for unique
  system/GUI timer retirement/refusal, root/user template modes, browser access
  and fake auth/control guards. Keep private identity semantics and inventory
  qualification separate; document original no-target-fetch Main convergence.

- Build the Sessions protected resource substage with original filesystem,
  browser/private-control, refreshed-auth, identity-proof and timer contracts.
  Add draft original controller ordering, install-missing prerequisites and
  explicitly managed synthetic model probes. Keep inventory adoption separate
  while qualification continues; restore the original direct-child browser
  declaration and status-only planning for explicit source-parent preparation.

- Preserve checkout-only Sessions convergence while an unrelated Inbox-backed
  supervisor runs; retain the original scoped system reconcile quiescence guard.

- Preserve failed-operation cleanup when Sessions SFTP setup fails, and enable
  internal SFTP only in the disposable owned SSH fixture.

- Add the Daybook Sessions controller-bundle source and locked environment stage,
  with quiescence checks and zero-upload current repeats; resource deployment and activation remain separate.

- Add disabled-first Daybook runtime staging with original enabled-install,
  quiescence, profile identity and drained-store guards; no source update or activation.

- Isolate managed Daybook executor-status JSON from login-profile output while
  preserving the original login context, application effects and exit status.

- Preserve the declared Daybook command environment across metadata delegation
  with an explicit readable cwd and direct execution. Keep the same-user path
  direct and retain authentication and timeout policies. Fixture setup selects
  managed Python explicitly.

- Add an owned Darwin GUI/SSH runtime-guard fixture with synthetic application
  state, actual installed-package provenance and explicit stop/failure/recovery
  effects. Its workflow is scoped to the implementation feature branch; it
  grants no inventory or source-transition authorization.

- Add the original hosted runtime stop sequence with shared window/quiescence
  predicates, executor-status effects counted as managed work, graceful TERM
  and keeper restoration on failure. Inventory dispatch remains unchanged
  while stop/replace/cutover native qualification is in progress.

- Port the original Daybook Sessions/Archive/Weeknotes declaration and eleven
  resource templates, retaining retired timers, identity and auth boundaries.
  Add pure local runtime observation and original transition predicates as
  groundwork for guarded host deployment; no inventory or activation switch.

- Define the protected Daybook schema-five runtime profile and action-aware
  default decision, retaining disabled installation and the original guarded
  update boundary. Add a pure monitor-only status client with strict TLS,
  bounded response parsing and a six-field operational metadata result; no
  executor-status fallback, Journal construction or inventory switch.

- Add a typed MinIO deployment with unchanged role templates and pinned
  server/client artifacts. Compare the owned alias, buckets, signed user
  credentials, policies and attachments before writes; refuse disabled users,
  immutable policy drift and unknown client failures. Manage data-root metadata
  without recursive object chmod/chown. Owned offline x86 KVM qualification
  completed28 phases and13 strict zero-change repeats. Separate inventory default
  first/explicit repeat completed70 operations with zero managed changes/uploads
  and exact protected state/health. Preserve the initial conditional-plan stop
  and exact false-operand proof without relabeling raw conditional rows. Earlier
  emulated evidence remains mechanism-only. Add current-root
  host-local admission, managed pinned-client/inactive-unit recovery and desired
  root credential rollout. Preserve honest partial prerequisite changes on a later
  IAM refusal and retain zero-change healthy repeats. The original Ansible
  half-applied root-rotation failure is retained and safely refused before writes.
  Use the verified official GitHub mc asset with exactly the same size/SHA/version
  instead of its unavailable legacy URL; matching installs do not download. The
  server source remains unavailable. The isolated offline KVM fixture records
  actual enabled-KVM provenance, resource limits and verified owned cleanup.
  Preserve failed attempts and separate the original S4 lag component receipt.

- Add typed alert-mail relay, smartd and ZED APIs plus Fractal's storage/backup
  monitoring and separate Nyxmon check stage. Original collector programs, unit
  policies, Python/Rust switch and Fractal-specific SQL semantics are retained.
  Current fresh compatible caches avoid collection; changed collector resources,
  missing/stale/incompatible caches trigger an explicitly managed refresh.
- Fresh Postfix bootstrap fills only an absent main.cf from the installed
  distribution default after genuinely absent package/tool/config admission;
  existing installed missing configurations refuse before deployment. The pinned
  MinIO mc default source uses its official GitHub asset with the same version
  and SHA256; current exact bytes are neither fetched nor replaced.

- Add persistent hdparm policy, Sanoid timer/policy, Samba Time Machine and batched
  generic share APIs from ops-library cf3a0c74. Preserve existing credentials and
  disabled accounts with native add-only admission; retain restart debt across
  interrupted config rollouts. Apply hdparm immediately only when its owned block
  changes, without hardware-state attestation. New Samba includes go at global
  end; existing include order remains untouched. See storage policy/Samba docs
  for the fresh-case oracle exception, RID and physical-hardware limits.

- Qualify delegated tunnel transport recovery on owned ARM Darwin and the normal
  owner-session path: actual default recovery and explicit/convenience repeats
  verify the already-stopped install without managed changes or uploads.
  Preserve earlier failure evidence and distinguish native expected-resource
  byte proof from the separate complete immutable installed-controller proof.

- Restore delegated macOS tunnel authorization transport/session parity with the
  original Ansible controller profile. Preserve strict identities, relay line
  and known hosts, validate/converge authorization before stopping the GUI job,
  and verify local stopped/resources state without an extra remote roundtrip.
  Keep local bounds; remove the added whole-SSH30-second deadline. Owned tunnel
  native proof can be selected independently of unchanged application fixtures.

- Add the original Python/Rust observation deployment, rollback, shadow comparison and removal APIs.
- Gate collection on declared changes or missing/stale observation state; unchanged fresh deploys verify read-only. This deliberately differs from Ansible's unconditional collection.
- Preserve software-live's specific Nyxmon re-enable/scheduling semantics and installed shared helper. Owned Ubuntu Python and Debian 13 Rust native qualification passed 33 phases per leg, including 16 strict zero-change repeats. Full CI and default/fleet inventory qualification passed. Default and fleet repeats made zero managed changes/uploads; fleet first only wrote the declared policy and ran its collector (2 managed, 1 upload), without an application upgrade. Debian shares the runner kernel and the deliberate shadow fault performs a real rollback before failing.

- Add the host-local OS apt maintenance API and exact Nyxmon check upsert
  semantics, with actual cf3 role-template parity. Preserve existing state,
  scheduled apt/reboot policy and disabled-role behavior; reload/restart only
  for managed changes. Owned Ubuntu Python and Debian 13 userspace Rust
  and four-host inventory qualification passed: first/repeat each completed
  five stages with zero managed changes and zero uploads.

- `ssh_guard`: optional timed revert, `timed_revert_seconds` (default `0`,
  off: the plain deploy plans and writes exactly as before; its read-only
  probe also reads the transaction state). Set to 60..3600, every sshd and
  fail2ban change runs as one host-side transaction
  (`base/files/ssh_guard_tx.py`, installed as
  `/usr/local/libexec/ops-deploy/ssh-guard-tx`) that holds one lock, snapshots
  the managed files and services, arms a one-shot systemd revert timer before
  the first change and runs the plain deploy's steps in their order. It is
  kept only when `confirm --generation N` arrives before the deadline over an
  SSH connection opened after the change (its sshd process started later; a
  multiplexed older connection is refused); otherwise the timer restores the files byte for byte
  and the services' enabled and active state (packages stay installed). A
  failing step reverts at once, a revert fires at most once, acts only on its
  own open transaction and leaves files someone changed afterwards alone
  (`superseded`). Every deploy, timed or not, refuses while a transaction is
  open. docs/base.md, "Timed revert".

- Add the independent `graphyard_conditions` deployment: compare declared
  disk-usage conditions through read-only SQLite, seed only missing or changed
  rows, and verify Graphyard's conditions API. Preserve existing staleness and
  evaluation settings when changing owned thresholds; disabled/unrelated rows
  remain untouched. Include an owned native Graphyard fixture.

- Complete OpsGate and Voxhelm ingress fanout with exact role templates,
  transaction-aware route publication and change-gated reload/restart handlers.
  Keep worker-internal Voxhelm routes blocked unless explicitly scoped.

- Check Homebrew formulae per formula with the roles' own `brew list --versions`
  in the Voxhelm, remote-worker and llama-server host steps; current Homebrew
  rejects the previous `--full-name --versions` listing, and the per-formula
  check also resolves renamed formulae such as `whisper-cpp`. The remote worker
  now publishes a changed runtime, model or file before restarting (as the role
  does), with a persisted restart intent, so a rejected download no longer stops
  a running worker, and gives created ancestor directories the requested owner
  and mode. A Voxhelm runtime sync no longer stops running units first; they
  restart after a successful sync, a newly selected extra whose requirements
  are missing requests that sync, and the source sync no longer deletes the
  rendered launchers. OpsGate's source sync keeps the rollback install's
  `*.egg-info` build metadata instead of deleting it on every run. Add
  Voxhelm/worker role parity checks and
  make OpsGate's follow `OPS_LIBRARY_PATH`. Add owned native Voxhelm
  control-plane and remote-worker fixtures and run all seven Mac fixtures in the
  native workflow, with exact owned-process cleanup. All seven owned ARM fixtures passed on the reviewed implementation; inventory rollout remains separate.

- Add complete native OpsGate, Voxhelm and remote-worker role APIs and original
  templates/defaults, with per-unit launchd semantics, selected runtime retention,
  explicit existing-artifact metadata continuity and verified changed downloads.
  Preserve OpsGate branch-tracking workspaces and Python/Rust rollback separately;
  compare bootstrap passwords with real read-only Django verification, and retain
  periodic pruning without kickstarting it. All seven owned ARM fixtures passed; inventory rollout remains separate.

- Add explicit native Darwin uv installation while retaining the existing Linux
  defaults and commands. Matching releases do not stage or repair metadata;
  invalid archives retain both installed binaries. Add owned ARM install/fault
  coverage and explicit remote-rsync selection/fresh-destination preparation in
  the existing checksum-based sync primitive. All seven owned ARM fixtures passed; inventory rollout remains separate.

- Add the pinned native llama-server role API, with masked credential stdin,
  existing-model metadata continuity, fresh-download checksum verification,
  change-triggered LaunchDaemon rollout, exact profile/auth readiness and the
  original disabled-state resource retention. All seven owned ARM fixtures passed; inventory rollout remains separate.

- Add a descriptor-only OpenSSH forwarding identity probe and an owned ARM
  macOS prerequisite workflow. Existing-key inspection creates no temporary
  private-key copy. The complete tunnel is qualified with an owned GUI owner,
  restricted relay, verified TLS, install-stopped transition and no-write repeats.

- Fix the drive fan controller's slew deadband: a duty less than one
  `decrease_step_pct` above the target (e.g. 38 % against a 35 % floor) now
  closes to the target after `decrease_hold_cycles` cycles instead of resting
  there. Increases, the fail-safe and larger step-downs are unchanged; `observe`
  still only records what it would set.

- Add `ops_deploy.infra.encrypted_volume`, the configure path of
  `encrypted_volume_prepare` for an existing LUKS volume: read-only admission
  (wrong UUID, non-LUKS device, foreign or conflicting mappings and mounts,
  read-only mount, duplicate fstab entry are refused before any operation),
  the keyfile through `secret_file`, the role's crypttab/fstab semantics,
  open only when closed and remount only when an existing entry changed. It
  never formats, closes, unmounts or switches the device path; a converged
  host gets no write.

- Add `ops_deploy.services.open_webui`, the port of `open_webui_venv_deploy`
  with pinned `open-webui` 0.7.2 on CPython 3.11.14 and the shipped install
  constraints of that version. The virtualenv is recreated and the package
  installed only when needed; the role's environment file, unit and route are
  rendered byte for byte; the generated `.webui_secret_key` and the data
  directory are never written. Both are qualified on an owned native Ubuntu
  fixture (`tests/integration/linux_apps`), including the role after pyinfra.

- Qualify the mail web APIs on an immutable owned x86 Linux fixture: fresh setup,
  authenticated release updates, config/credential changes, recovery and nine
  zero-change repeats. Preserve the original failed fixture run and separate
  inventory rollout status from the native API proof.

- Add typed native mail backend, edge relay and spam filtering deployments,
  preserving current packages, mailbox/queue state, credentials, SQL ownership,
  aliases, DKIM/SRS, TLS and existing resolver/milter policy. Retain conditional
  native password verification, bounded transient PostgreSQL definition checks,
  and durable per-daemon restart/reload recovery after interrupted changes.
  Refuse a spam monitoring-probe source inside the local/trusted-relay networks
  and legacy domain aliases without a hosted alias domain before connecting.
  Refuse legacy-mode forwards and non-5432 SQL ports, resolve overlapping alias
  declarations once per address, and refuse SHA512-CRYPT salts that native
  crypt would read as a rounds directive.
  Add an owned package-absent native qualification workflow (two systemd-nspawn
  systems, package-fault refusal, fresh install, owned mail flows and repeat).
- Refuse malformed or unsupported monitor-mailbox SHA512-CRYPT verifiers before
  treating Dovecot's mismatch status as permission to change the stored password;
  qualified current hashes retain their existing behavior and bytes.

- Add the shared mail database foundation: conditional SCRAM role reconciliation,
  create-only database state, and read-only application requirements. Preserve
  existing ownership/grants and matching verifiers; refuse unknown or
  inconsistent credential state before reconciliation.

- Add native Darwin hostname convergence and the complete Graphyard Vector
  Homebrew/launchd/newsyslog role branch, with masked stdin credentials,
  candidate validation, retained data and zero-staging no-ops. Keep Linux
  behavior and support literal-space filesystem excludes safely. Add owned
  macOS qualification and Linux ban-persistence/sudo-stdin fixture coverage.

- Add ordinary PostfixAdmin and SnappyMail deployment APIs with pinned code
  manifests, preserved verifying credentials and mutable data, complete staged
  PHP/FPM/nginx validation, bounded owned-file recovery, and no-stage repeats.
  Existing PostfixAdmin schemas are admitted read-only; the selected upstream
  bootstrap is restricted to an empty database. Both routes expose an explicit
  `traefik_sts_preload` option, defaulting to false.

- Make installed Rust release validation genuinely read-only on a current layout.
  Classify needed root metadata or owned staging repairs as managed changes,
  preserve existing-binary restart/prune semantics, and refuse symlink roots.

- Add the full ordinary Unbound/DNS deployment with conditional blocklist/DDNS jobs, validated owned configuration replacement and rollback, authenticated status endpoint and explicit no-write convergence. Keep current package and endpoint runtime selections. DNS alone opts into change-gated transient metrics validation; existing helper callers retain their defaults.

- Add the Mailgun relay deployment and Traefik ingress with the existing
  Python/Rust switch, strict staged archives, shared secret configuration and
  live implementation verification. Preserve Python source/runtime by default;
  installing/updating it requires an explicit choice. Retain rollback independently
  of a working Rust release and recover restart intent after an interrupted deploy.

- `thermal_monitoring` `fan_control`: `active` now returns positions an
  earlier run still holds but no longer manages (a changed managed set) to BMC
  auto, read back, before it takes control, instead of leaving them manual
  and dropping them from the record the stop helper acts on; it refuses (exit
  78, no write) when that record is from another board, BMC or firmware. The
  calibration guard now treats an unknown scan state (failed `zpool status`,
  a missing pool, no scan line) as "scan state unknown" and does not
  calibrate, instead of as "no scan running". `observe` is unchanged.

- Add native macOS Ollama Homebrew/LaunchDaemon deployment, preserving installed
  formulas and retained model contents, with role-compatible identity,
  directory, conflict and service behavior. Unchanged running jobs are retained
  without staging/helper writes or restarts; intentional plist changes restart
  the selected label. Add an isolated hosted macOS integration workflow.

- Preserve the monitor relay service account’s absent home directory, matching
  the original role’s `create_home: false`.

- Add native monitor mailbox/Maildir and mail cleanup/relay probe provisioning,
  with unchanged role templates, Dovecot stdin password transport and scoped SQL.
  Add IMAP SiteCheck validation and opt-in managed privacy/processing-lease guards.

- Add ordinary Traefik deployment for declared transaction-managed hosts using the existing engine, isolated candidate proof, detached complete-file recovery and a no-staging converged path. Preserve the separate patch updater and non-enrolled installation API.

- Add standalone mail and torrent VPN metrics endpoint deploys using the existing
  Python/Rust switch, Basic Auth, role templates and service identities. Preserve
  recursive queue ACLs, probe-state exports and the torrent root collector/timer.
  Converged repeats perform no deploy mutations; collector output is initialized
  only when absent, invalid, stale, affected by changed inputs or needed to seed
  an unarmed timer. The mail Python wrapper verifies passwords on stdin, matching
  the paired role security repair.

- Wait for UniFi JSON readiness (`meta.up=true`) before completing deployment; HTTP200 startup pages are not readiness. Create usable string-valued HA privilege references and repair legacy-only references in place while preserving working mixed layouts and record IDs.

- Add initialized-controller UniFi routine deployments with explicit verified package updates, Java/Mongo package presence, authenticated Mongo/HA reconciliation and a disposable real Linux integration workflow. Initialize the absent controller's private external-database selectors before vendor startup; preserve existing controller configuration and database selection. Missing-controller admission requires empty application/statistics/audit databases and effective write/index privileges before vendor initialization.

- Add native MeTube Git/Angular/uv deployment with staged runtime/UI qualification,
  retained media/state, queue protection and role-compatible systemd/Traefik artifacts.

- Vector producers: validate converged Logyard/Graphyard fragments in place
  without temporary staging writes. Retain staging before content or metadata
  repairs and classify those temporary writes as mutations. Preserve source
  tokens, package choices, other fragments and restart conditions.

- Allow Graphyard's `Influx.data_dir_mode` to preserve an existing private
  `0700` data directory during ordinary stack convergence. The default remains
  the role's `0755`; no data, container or source selection changes.

- Minecraft: add explicit started/stopped deployment state, preserving enabled
  stopped servers without runtime start/restart or live health claims. Maintain
  UFW rules without activating an inactive firewall for stopped deployment;
  require active UFW before all mutations for a running deployment. Add a real
  Forge first-deploy, repeat, normal-update and stopped-preservation smoke test.
  Accept Forge's clean RCON stop status 143 and treat absent mcrcon/configuration
  as expected first-install states before strict output verification.

- Keep Mastodon dependency inspection read-only with Bundler checks in dry-run
  mode, preserving lockfile timestamps and avoiding false restart debt after a
  runtime update. Genuine after-start input changes still require rollout.

- Reject shell syntax that cannot remain literal in Mastodon unquoted environment
  assignments before any host fact or operation; preserve quoted From addresses.

- `nyxmon`: the Python agent fallback is retired (port of ops-library
  2.75.0). `NyxmonConfig.agent_impl` is removed (an unknown field now), and
  `deploy_nyxmon` stops before any operation without `agent_rust_version`.
  `nyxmon-monitor.service` starts the versioned Rust binary itself instead of
  the venv `start-agent`; the `agent-impl.conf` template is gone. On a host
  deployed before, the version the old drop-in selected is read for
  `.previous-version`, then exactly
  `/etc/systemd/system/nyxmon-monitor.service.d/agent-impl.conf` is removed
  (anything there but a regular file stops the deploy), with one reload and
  restart of the monitor; the other drop-ins stay. The agent check accepts
  only the versioned binary (`/proc/<pid>/exe`); a unit change or the
  removal also re-runs the pruning. Rollback is pinning the previous release
  again. `tests/smoke/test_nyxmon_smoke.py` needs `NYXMON_AGENT_ARCHIVE`
  (an archive built for the VM) and skips without it. The vendored role
  templates follow (`nyxmon_deploy__nyxmon-monitor.service.j2` updated,
  `nyxmon_deploy__agent-impl.conf.j2` removed); the `nyxmon_deploy` digest in
  `tests/parity/ops_library_roles.json` is not updated here (it was already
  behind ops-library main before this change).

- Add the existing-install Mastodon selected-release API: immutable candidate
  and ruby-build provenance, protected Git updates, rbenv/nvm runtime and locked
  dependency convergence, secret-safe env, migration identities, genuine asset
  outputs, durable retry debt, ordered single application rollout, maintenance
  schedule and federation-cache verification. Retain the configuration-only
  compatibility API; do not bootstrap databases/users or add lifecycle actions.

- Extend Mastodon existing-install configuration mapping to existing delegated
  domains, explicit process sizing, federation nginx caching/timing and local
  domain discovery routing. Role defaults/templates and immutable source,
  runtime, environment, data and maintenance boundaries remain unchanged.

- `thermal_monitoring`: optional `fan_control` block, a drive-aware case-fan
  controller (`drive-fan-control.service`, `files/drive_fan_control.py`,
  standard library only) for boards whose BMC drives the case fans from the
  CPU alone. Modes `observe` (compute and record, never write the BMC),
  `active` and `calibrate` (once per id: header mapping and duty staircase,
  BMC restored). HDD temperatures only for spinning disks (`hdparm -C`, then
  `smartctl -n standby`) every `hdd_interval_s`, NVMe and CPU from hwmon every
  cycle, scrub/resilver feed-forward, piecewise linear curves, slewed
  decreases. Only the managed positions go to manual; protected ones (the CPU
  fan) stay auto. Board and firmware must match (exit 78 otherwise); every
  BMC write attempt keeps the other bytes as read right before it and is read
  back. 100 % on missing, stale or failing inputs and stalled fans; a clean
  stop restores BMC auto (read back), any other stop sets 100 %, both only on
  the board and firmware control was taken on; `observe` never writes the
  BMC, also not positions an earlier run left. Calibration is skipped
  (retried at the next start) or aborted while inputs fail, a scrub runs or
  the drives warm up, and does not run while an earlier run still holds fans.
  `Type=notify` with a watchdog; numeric metrics
  files for the thermal endpoint's `sysfs_sensors`. The deploy refuses before
  any operation unless board, BMC identity and firmware match and every
  unmanaged fan position is auto, and checks that the started service reports
  a healthy cycle of its own in the configured mode. Without the block the
  plans are unchanged (golden test). ASRock Rack AST2600 commands (TSDQA-72).

- `tests/test_become_environment_secrets.py` follows calls by function name
  only within one program. The package is one: its modules and every host
  script one of them imports or loads as a module (a module loader such as
  `spec_from_file_location`, under any name, in a module that names the
  script), all of them seeing all of its names. Every other host script
  under `files/` is a program of its own and sees the package only if it
  imports it. Before, all modules and host scripts shared one name space: a
  further host script with generic method names (`update`, a runner called
  as `run`) linked package code through `base/files/stale_exe_restart.py`'s
  `run()` to its `runuser` call and flagged `django_site`'s env-file
  `DATABASE_URL`. A file that uses a module loader must now name the host
  script it loads or be listed in `LOADS_NO_HOST_SCRIPT` (the Traefik
  transaction runner and retention, which load their engine, and
  FastDeploy's `ensure_token_user.py`). New tests pin a package leak and a
  host script's own leak (both still caught), that false positive, a
  package module reaching a host script's user switch through an import, a
  module loader (also an aliased one) or the loaded module passed on, a
  loaded script reaching the package's through a module handed to it, and
  a host script reaching the package or the script next to it through an
  import. Test and docs only.

- `ssh_guard` (`ops_deploy.base`) fixes fail2ban's CVE-2026-109786 and is
  extended (docs/base.md, "ssh_guard"). New `fail2ban_sshd_filter_fix`
  (default `auto`) writes `/etc/fail2ban/filter.d/sshd.local` with the two
  lines of upstream fail2ban ddd879d while the packaged sshd filter still
  accepts `on <token>`, removes it once the package is fixed, and refuses a
  `sshd.local` it did not write. New jail keys `fail2ban_banaction`
  (`nftables…`/`iptables…` only), `fail2ban_journalmatch`,
  `fail2ban_ban_only`; `fail2ban_no_recommends`; `python3-systemd` for the
  systemd backend is installed first, fail2ban and `nftables` (for an
  nftables ban action) after fail2ban has loaded the fixed filter. Gates after every fail2ban
  change (and when the running jail still lacks the fix) stop fail2ban and
  fail the deploy on a vulnerable loaded filter or a missing/foreign ban
  action. New sshd fields `max_startups`, `per_source_net_block_size`,
  `per_source_penalties`, `per_source_penalty_exempt_list`, refused at plan
  time on an OpenSSH too old for them (`ssh -V`); a changed drop-in is
  checked with `sshd -t` and its effective values with `sshd -T` (numbers by
  value) before the reload. Plan-time refusals: an `sshd-session` the filter ignores, an
  enabled `nftables.service`, an unresolvable port name. Without a configured
  ban action, `nftables` is installed when the jail inherits an nftables
  action from fail2ban's other jail files. With only the role's fields the
  jail and drop-in stay byte-identical to the role; the default config now
  also manages the filter override, the gates and `python3-systemd`. The
  Docker fixture test now runs an exposed host (vulnerable filter loaded, nft
  missing) through the fix, spoof regression, IPv4/IPv6 nftables bans and the
  gates.

- `stale_exe_restart` docs: the removal steps first make the oneshot
  impossible to start (timer disabled, apt hook and service unit file deleted,
  `daemon-reload`) and then stop a queued or running run, which has already
  loaded the allowlist and could still restart a unit. Docs only.

- New base deploy `stale_exe_restart` (`ops_deploy.base`, no ops-library role):
  restarts allowlisted units that still run a replaced package binary, e.g. an
  nginx a service runs under its own unit, which no reload and no maintainer
  script ever restarts. Installs a host program
  (`/usr/local/libexec/ops-deploy/stale-exe-restart`), its allowlist, a oneshot
  with an hourly timer and an apt `DPkg::Post-Invoke` hook that only queues the
  oneshot. A unit is restarted at most once per installed binary and only when
  dpkg is idle, every process of the unit runs the stale image in the host
  namespace, the binary is the configured package's (`dpkg -S`, `ii`,
  `dpkg --verify`), `ExecStart` is exactly the approved argv (D-Bus), no unit
  edit is pending and the configuration test passes as the unit's user; all of
  it is checked again right before a `systemctl try-restart`, and a damaged
  state file blocks every action. Post checks verify the new image and an
  optional local HTTP probe. Other
  units are only reported (stale executables, deleted libraries). The deploy
  never restarts a consumer unit itself; a read-only `report` runs while
  planning. Tests: decision table, fake connector, Docker (trixie, systemd,
  nginx, real apt reinstall through the hook).

- `thermal_monitoring`: `ThermalCheckConfig` / `deploy_thermal_check`, only
  the endpoint's Nyxmon json-metrics check (the same `JsonMetricsCheck` and
  upsert as `nyxmon_check`, the endpoint password as its login), for a play
  that upserts the check into a Nyxmon on another host than the endpoint. The
  check's user and database (`site_path/db.sqlite3`) must be that Nyxmon's;
  the password is checked before any operation, also without a login.
  `deploy_thermal_monitoring` is unchanged.

- Traefik compatibility proof (`ops_deploy.infra.traefik_tx.proof`): a
  `.yaml`/`.yml` dynamic file whose content starts with `{` is read as the JSON
  document it is (JSON is YAML; Traefik loads it) with the standard library's
  `json`, giving the same router names as the same data in block style: the
  keys below `http`/`tcp`/`udp` `routers`, none for a file with middlewares
  only. Before, the proof refused such a file as unsupported YAML, so a host
  with one could not be updated. Only strict JSON is read; a syntax error
  (with its line), duplicate keys, `NaN`/`Infinity`, `<<` keys or a section
  that is neither an object nor `null` are refused, and a file that is not
  UTF-8 or not valid TOML is now refused by name and position, without the
  decoder's text (which can quote the file). Block-style YAML and TOML
  are read as before. New read-only `proof.py --routes request.json`: reads
  the live dynamic files exactly as the proof does (no lock, no unit, nothing
  written) and prints the route file and router counts or the same refusal,
  so a controller can find an unreadable route file before a transaction
  writes anything. The proof record format is unchanged.

- `sync_tree` no longer reports a mutation for rsync
  cannot-delete-nonempty diagnostics and their exact impossible directory
  deletion candidates. Protected descendants remain untouched; real transfers,
  permission changes, removable file/directory deletions and unknown output
  retain their existing change/error handling.

- Add deploy-only `minecraft_java` for vanilla/Forge servers, guarded loader
  switches, verified JARs, mods, UFW and change-gated systemd rollout. RCON
  credentials remain on stdin/in protected files, including graceful stop.
  Existing backup jobs and archives are left untouched. Download staging runs
  as the service user, loader transitions resume safely after partial failure,
  and semantic config comparison tolerates Java startup rewrites/added UUIDs.
  First deploys tolerate absent JARs and missing/unsupported mcrcon via strict
  probes, with a required post-build version check. Pending-loader manual
  recovery is documented.

- Mastodon configuration convergence now refuses a changed Traefik route while
  a transaction holds its host lock, through the existing guarded route writer.
  An unchanged route runs no guard and remains free of mutations.

- Traefik rollback set (`ops_deploy.infra.traefik_tx`): an optional policy key
  `rollback_archive` (`root` below `mount`) makes the engine's `binary` write
  its full pre-change archive to `<root>/<transaction>.tar.gz` on an external
  disk and name it in `backup.json`. The transaction is refused before anything
  is written unless `mount` is a read-write mount point, root's and writable by
  nobody else, and refused when a directory below it is a symlink, not root's,
  writable by others or on another device. The directories are opened through
  descriptors and the archive is created exclusively in the opened directory,
  so an unmount or a swapped directory after the checks cannot redirect it;
  nothing falls back to the system disk. Without the key the
  engine is unchanged (parity with ops-library 3110a0f1). A rebaseline reads
  the route files from the external archive too. New host program
  `retention.py` (run by `runner.py retention` and
  `transport.retention_host`): keeps the `keep_minimal` newest transaction
  directories with their rollback artifact (`original`, `request.json`,
  `backup.json`), the `keep_full` newest of them with `prechange.tar.gz`, the
  recorded transaction always, and removes older directories and `candidate`
  files. By default a read-only listing (no lock, no writes); `apply` takes the
  engine lock, needs a `clear` record and writes `retention.json` into trimmed
  directories. External archives are listed, never removed. Nothing runs it
  automatically.

- Route writers refuse while a Traefik transaction holds its host lock: a
  read-only guard (`/proc/locks`, never takes the lock) runs in front of every
  change of a file in `/etc/traefik/dynamic` by `traefik_route`, the new
  `services._traefik_routes.route_put`/`route_absent` (gotosocial,
  django_site noindex, unifi, vaultwarden, zellij ingress, work_app removal),
  `_lifecycle.remove_path` below the dynamic directory (compose_app,
  fastdeploy, nyxmon removal), the work_app restore's route and the fastdeploy
  restore (checked once up front, not on a dry run). The guard fails the
  operation before the write. Unchanged deploys run no guard and stay at zero
  changes; a changed one shows one more command.

- `ops_deploy.infra.traefik_tx.proof` (new): the isolated native
  compatibility proof the transaction engine's `binary` action requires. On
  the host, as root and standard library only, it holds the transaction lock,
  copies the static config (only `api.insecure = true` added), the dynamic
  tree and the approved ACME stores into a work directory, takes the
  candidate from the checksum-pinned archive, and starts the installed and the
  candidate executable, both checked to be native builds, each in a transient
  systemd unit with `PrivateNetwork=yes`, a read-only file system and the
  copies bound over the live paths. A pair passes when every router is
  `enabled` and the `@file` routers are exactly the ones the dynamic files
  define; the proof passes when both pass with the same routers and the live
  identity is unchanged. The proof file under
  `/var/lib/traefik-update-proofs/` keeps the 2026-09 format's keys first and
  is never overwritten; `proof.compatibility()` turns it into the engine's
  block. Golden format test, tests that run the whole proof with a stand-in
  Traefik, and a VM proof with real Traefik 3.7.14/3.7.16 (broken route,
  undecodable file, interrupts, engine update with the resulting block).
  Nothing uploads or runs it yet; no deploy changes.

- `ops_deploy.infra.traefik_tx.transport` and `.runner` (new): detached Traefik
  transactions. `stage_transaction` puts engine, host program and request into
  a root-only `/var/lib/traefik-transport/<id>` and has the host download the
  exact release archive (refused unless it has the approved SHA256, before any
  `pending` record is needed); `start_transaction` launches
  `traefik-tx-<id>.service` with `systemd-run` (`RuntimeMaxSec`, `--collect`),
  so an SSH drop or a killed controller no longer interrupts replace, verify
  and rollback; `poll_transaction`/`wait_for_transaction` read the result over
  new connections; `cleanup_transaction` and a read-only `inspect_host`. When
  the unit fails (killed, timed out, stopped, no usable result, record left
  `pending`), `OnFailure=` runs `traefik-tx-safe-restore@<id>.service`: only
  for this transport's own `pending` binary transaction with the `original`
  binary at hand and a live binary that differs, it puts the original back,
  restarts and probes like the engine's rollback and records `recovery` (or
  `degraded`), never `clear`. Each step is a script on stdin over a new
  connection; errors are fixed reasons without host names. Nothing calls the
  transport yet; no deploy changes.

- Traefik health probes (`ops_deploy.infra.traefik_probes`): port of the
  `health_probe_capture` and `health_probe` task entries of ops-library's
  `traefik_deploy` role, checked against ops-library `3110a0f1`. The probe
  program is vendored byte for byte (`infra/files/traefik_health_probe.py`,
  also in the drift test). `capture_traefik_health_probes` captures a fresh
  baseline read-only from a private temporary directory;
  `deploy_traefik_health_probes` installs program and baseline under
  `/var/lib/traefik-update-probes` (`checks.json` byte-identical to the role's,
  through `secret_file`) and verifies live ingress with a read-only check;
  `verify_traefik_health_probes` checks the installed probes, runs `health`
  and returns the argv/SHA256 commands of a transaction request. Capture and
  verify run through a `Runner` and report fixed reasons, never the probed
  hosts. Specs are strict (addresses must be IP literals) and an empty probe
  list is refused. No transaction, prepare or live wiring; see the Traefik
  page.

- UniFi existing-install admission now requires an explicit
  `installed_package_version`, compared exactly with the installed Debian
  package and status. Only the qualified `9.5.21-31260-1` build of role
  release `9.5.21` is accepted; the former configurable `version` option is
  removed. Other builds/revisions/releases require reviewed qualification,
  never silent equivalence or upgrades.

- `ops_deploy.infra.traefik_tx.engine`: new `rebaseline` action (ops-deploy
  only; the reference engine refuses it as unknown). On a `clear` record whose
  identity differs from the live one only in the dynamic route tree hash, and
  once the baseline probe passes, it writes a new `clear` record with
  `rebaselined_from`, the previous and new route digests and the names of the
  added, modified and removed route files (from the last rebaseline's
  `route-inventory.json` or the previous transaction's `prechange.tar.gz`,
  each used only when it reproduces the previous digest exactly; otherwise
  `unavailable`). Pending, recovery and degraded records, any binary, static
  config, unit or machine drift, no route drift, a failing probe and a change
  during the probe are refused without writing anything. Never restarts
  Traefik. Nothing calls it yet. Tests: `tests/test_traefik_tx_rebaseline.py`.

- `ops_deploy.infra.traefik_tx.engine` (new): the host side of the guarded
  Traefik transaction workflow, ported from ops-library's
  `traefik_transaction.py` (3110a0f1) for `inspect`, `binary` and `resume`.
  Same state directory, lock, record schema, request format, refusal messages
  and exit codes, so records written by either engine load unchanged in the
  other and the two exclude each other on the lock. `enroll`, `alias`,
  `metrics_bind` and `acme_storage` are refused before anything is read or
  written and stay with the Ansible entry. Standard library only, under 1,500
  lines. `tests/test_traefik_tx_parity.py` runs both engines (the reference
  vendored under `tests/parity/traefik_deploy/`) through the same requests on a
  fake host and requires identical results, refusals and files. Nothing uploads
  or runs the engine yet; no deploy changes.

- `ops_deploy.infra.traefik_release` (new): a pure patch-line release
  resolver for unattended Traefik binary updates. From a decoded GitHub
  release list, a `PatchPolicy(line, cooldown_hours)`, the installed version
  and `now` it picks the newest release `v<line>.<n>` above the installed
  patch that is neither draft nor prerelease, is at least `cooldown_hours`
  old, has the Linux archive and `checksums.txt` at their canonical GitHub
  download URLs and exactly one well-formed sha256 line for the archive (the
  checksums text comes from an injected callable, newest candidate first).
  It never downgrades or reinstalls, ignores older lines such as the
  interleaved 2.11.x and only reports a newer minor or major
  (`minor_available`). Every passed-over patch is listed with a closed skip
  reason; bad policy, version or release data raise. Nothing installs from
  it yet; the transaction workflow stays the only binary write path. Tests
  use fixtures only (no network). See "Patch-line release resolver" on the
  Traefik page.

- `nyxmon_site_checks`: new `remove_checks`, names of checks of the service to
  delete. A named check goes with its `check_result` and
  `check_notification_state` rows, as Nyxmon's dashboard deletes one
  (`HealthCheck.delete()`); a name that is not there is converged. The run
  refuses before any write when another table references `health_check` or
  when a check to delete is claimed by an agent (`status='processing'`).
  `checks` may now be empty when `remove_checks` names a check, and a missing
  service row is then not created. Configs without `remove_checks` send the
  same stdin payload (the plain list of checks) and behave as before.

- Add `unifi` existing-install configuration convergence with strict MongoDB/HA
  admission, secret Java argument file, role-identical unit/route/log templates,
  change-gated restart and optional UFW rules. No installation, upgrade, database
  provisioning or lifecycle support; check mode uses a private temporary mongosh
  HOME. Ansible remains the default until separately authorized live proof.

- Add bounded Mastodon existing-install configuration convergence. Source,
  environment, dependencies and assets must already match; bootstrap, upgrades,
  migrations and lifecycle operations remain unsupported. No live proof yet.

- Local backups and restore work directories (`nyxmon`, `fastdeploy`,
  `work_app`, `traefik`): new `required_mount` on the backup and restore
  configs and `retain_count`/`retain_days` on the backup configs (new
  "Local backups" concept page). With `required_mount` the run checks on the
  host, before its first write, that the mount point carries a real
  filesystem (`findmnt --types noautofs`, an automount alone does not count)
  and that the backup root, the restore's work directory and FastDeploy's
  safety-backup root resolve below it, and stops otherwise; the configs
  refuse such paths outside the mount. With retention, each backup records
  its snapshot in `<root>/.ops-deploy-snapshots/` and prunes recorded ones
  beyond the newest `retain_count` per prefix or older than `retain_days`;
  such a backup refuses a name already taken (directory, either archive or
  record); the snapshot just written and unrecorded snapshots (Ansible's,
  older ones) are never removed, and a restore never prunes
  (`FastdeployRestoreConfig.safety_backup_retention` records its safety
  backup). `FastdeployRestoreConfig.safety_backup_root` names the safety
  backup's root (default unchanged); with `required_mount` the FastDeploy
  restore's passfile directory moves from `/tmp` below `temp_dir`. Restore
  work directories now go on
  failure too: the Traefik restore traps `EXIT` (nyxmon checks the mount
  before its cleanup trap), and the work_app restore
  removes its staging directory right after the last step that reads it and,
  with `cleanup`, when any step before that fails (formerly it stayed until
  the next restore). Defaults are unchanged otherwise: no mount check, no
  retention, same archive contents and restore semantics.
- `ops_deploy.backups` (new package, outside the size-capped shared layer):
  the steps a deploy or an explicit backup command runs before it changes
  anything, from the controller over ssh (script on stdin, `BatchMode=yes`).
  `run_echoport_backup` runs a registered Echoport target synchronously
  (`manage.py backup <target> --triggered-by <label>` as the Echoport user),
  parses run ID, object and size (and a checksum when Echoport prints one),
  checks the object with `mc stat` through Echoport's mc alias (exact size;
  with a checksum also `sha256sum` over the object) and returns the run ID
  with a restore hint; any failure raises `EchoportBackupError`.
  `require_mount` (`findmnt`, optionally fstype/source, read-write) raises
  `MountMissingError` and never creates anything. `local_snapshot` writes a
  rollback `tar.gz` only under an explicitly configured directory on a
  mounted disk (walked down from the mount point without following any
  symlink, each missing level created alone with mode 0700, then checked with
  `pwd -P` and `findmnt --target`), through an exclusive `mktemp` partial
  file that a failed or interrupted run removes, with retention by count and
  age that never removes the new archive or files of another name and fails
  the run when a listing fails. A timeout stops the work: the local process
  group gets `SIGTERM`, then `SIGKILL`, and over ssh the remote command runs
  under coreutils `timeout`. The guard and the snapshot also come as pyinfra
  commands.
  See the new "Backups before a deploy" page.

- `bind`: port of the `bind_authoritative_deploy` role (deploy only),
  checked against ops-library main `06394c81` (2.64.5), as
  `ops_deploy.infra.bind` (`BindConfig`, `deploy_bind`; its own "BIND" page).
  The role's five templates ship unchanged and render as Ansible renders
  them, so `named.conf`, `named.conf.options`, `named.conf.local` and
  `named.conf.keys` are byte-identical to files Ansible rendered from the
  role (`tests/parity/bind_authoritative_deploy/`). A small bash script
  (`files/bind_config.sh`, standard tools only) compares the files on the
  host (the TSIG key file only on stdin) and plans nothing on a converged
  host. Before it changes a file it runs `named-checkzone` on changed zone
  files (with a greater serial for a changed static zone) and
  `named-checkconf -t` on a copy of the configuration tree with every
  candidate in place; only then are the changed files renamed into place in
  the role's order, so a configuration named rejects is never installed or
  reloaded. No backups or rollback: an I/O error between renames leaves the
  files installed so far, as the role would, and the next run completes them;
  a reload a run never reached is made by the next run (a file newer than
  named's last configuration load). Dynamic (RFC 2136) zone files are only
  seeded when neither the file nor its journal exists, and never read,
  replaced or reset; a lone journal, a journal next to a changing static
  zone, non-regular managed paths and a clock behind named's last
  configuration load are refused before any change. Only the role's default
  paths (`/etc/bind`, `/var/cache/bind`, `/var/lib/bind`, `named.conf.keys`,
  the role's builtin zones file) and zone files that are `db.*` names of their
  own (no `.jnl`, none of the package's zone files) are deployed; anything
  else is refused before the host is contacted. Adds an
  opt-in Docker test against real named (`BIND_DOCKER_CONTAINER`, including
  an `nsupdate` followed by deploys that leave the dynamic zone and its
  journal untouched) and the role's digest to the drift manifest.

- New base deploy `unattended_upgrades` (`UnattendedUpgradesConfig`,
  `deploy_unattended_upgrades`): daily security updates with the
  distribution's `unattended-upgrades` and needrestart, on Debian 12 and 13
  and Ubuntu 24.04 under systemd (other releases are refused). It writes two
  drop-ins and no packaged file: `/etc/apt/apt.conf.d/52ops-deploy-unattended-upgrades`
  (daily run on, the packaged origin lists replaced with `#clear`:
  Debian `-security` only, optionally the point-release archive; Ubuntu
  release, `-security` and ESM security pockets, never `-updates`; blacklist,
  kernel cleanup, automatic reboot off by default) and
  `/etc/needrestart/conf.d/60-ops-deploy-unattended-upgrades.conf`
  (`automatic` restarts by default, `list`, or `unmanaged`). Missing packages
  are installed; nothing else is updated, so a converged host plans no
  change. A read-only check compares `apt-config dump` with the policy and
  requires the `apt-daily` timers to be enabled. There is no ops-library role
  to port. Fake-connector tests and an opt-in Docker test against real
  Debian 12, Debian 13 and Ubuntu 24.04 containers. See
  [base deploys](base.md#unattended_upgrades).

- New service `os_lifecycle`: a read-only OS lifecycle report per Debian or
  Ubuntu host (support and EOL horizon from `distro-info-data` with an
  embedded endoflife.date snapshot as the second source, upgrade due, pending
  security updates and the age of the oldest, security index age, held
  packages, unattended-upgrades enabled and last success, reboot required and
  since when, uptime), written hourly by a sandboxed collector timer. Hosts on
  the monitoring network serve it on an authenticated endpoint (port 9113,
  metrics-httpd `json-file` through the shared switch, reused unchanged, or a
  Python fallback); hosts that must not join that network get no listener,
  only a root-owned `authorized_keys` line `restrict,command="... show"` for
  a dedicated collector key, and an endpoint host pulls their reports over
  SSH with pinned host keys and serves the combined file (port 9114).
  Unit names and `/etc/os-lifecycle` are fixed; a deploy refuses a host that
  keeps units or secrets of a mode its configuration leaves (`ssh` after
  `endpoint`, an endpoint without `remote` after one with it).
  `deploy_os_lifecycle_checks` upserts one Nyxmon json-metrics check per
  host with the design's thresholds (`Thresholds`, `endpoint_rules`,
  `remote_rules`). See `docs/services/os_lifecycle.md`.

- `graphyard` core: `graphyard-web.service` and `graphyard-agent.service`
  declare `Wants=` + `After=` on `graphyard-runtime.service` instead of
  `Requires=`. The role templates are shipped unchanged (ops-library
  `graphyard_deploy`, "Unit dependencies"). Before, the container CA
  activation's stop and start of the runtime stopped web and agent and did not
  start them again (macmini, 2026-10-21, four hours down). Now a restart, a
  stop and start or a failed start of the runtime leaves both running. The Rust agent
  drop-in is unchanged. The first deploy with this change rewrites both unit
  files and restarts web and agent once. Vendored parity templates and
  `tests/parity/ops_library_roles.json` (`graphyard_deploy`) follow ops-library
  main `d8eba948`.

- `ssh_guard`: `SshGuardConfig.fail2ban_maxretry` is a strict int. A bool,
  string or float was coerced (`True` to `1`, `"03"` to `3`), so the jail file
  differed from the role's render of the same value; such a value is now
  refused when the config is built. Ints render as before.

- `traefik_route`: a route file that holds a basic-auth hash, in its new or
  its deployed content, is now written with `secret_file` instead of
  `files.put`, so `--diff` (ops-control's `just pyinfra-check`, `--dry
  --diff`) no longer prints the old and new bcrypt hash; such a route shows
  only as a changed operation. pyinfra 3.10 has no per-operation diff switch
  (`DIFF` is global). Bytes, `root:root 0644`, hash reuse, change detection
  and Traefik restarts are unchanged; routes without a hash are still diffed.
  With `secret_file` an owner- or mode-only difference rewrites the file, a
  symlinked route path is refused, and every route operation reads the
  deployed file. Test harness: `run_deploy_fake(..., pyinfra_config=...)` and
  `FakeRun.secret_files`, `written_paths` and `written(path)`; new
  `tests/test_traefik_route_diff.py` and jellyfin/homelab `--diff` tests.

- `django_site`: optional `echoport: EchoportTarget | None` registers a generic
  paths backup target through the shared Echoport upsert after health checks.
  Configure SQLite online backup and/or file/directory paths, restore service
  and owner, and schedule policy. Unset keeps the existing deploy behavior.
  See [optional Echoport backups](services/django_site.md#optional-echoport-backups).

- `thermal_monitoring`, `logyard` (the health endpoint) and `static_site`:
  select the endpoint's HTTP server, the role's Python script or the pinned
  Rust `metrics-httpd`, the port of ops-library's `metrics_httpd_switch`
  (`rust/metrics-httpd/PLAN.md` 7.2 and 7.4, slice S5e). New config fields
  `httpd_impl` (`python` | `rust`, default `python`), `httpd_rust_version`
  and `httpd_rust_sha256` (on `ThermalMonitoringConfig`,
  `StaticSiteConfig` and logyard's `HealthEndpoint`). With a version the
  release is installed through `helpers.rust_release` and its
  `--check-config` runs as the unit's user in the unit's sandbox, also on
  Python (a failure there only warns); `rust` writes the drop-in
  `<unit>.service.d/metrics-httpd-impl.conf` (the role's template, vendored
  in `tests/parity/ansible` and checked like the other copies), which
  reloads systemd and restarts the unit. After the restart every run checks,
  read-only, that the unit runs the selected server and answers an
  unauthenticated request as the role expects; then the unit's pin moves
  and old releases are pruned. The shared module is
  `services/_metrics_httpd` (outside the size-capped layer) with ops-library's
  `plugins/filter/metrics_httpd.py` vendored byte for byte as `rules.py`
  (`tests/test_ops_library_drift.py`). The default (`python`, no version)
  installs nothing and renders the same files as before; every run now adds
  one read-only check of the endpoint unit. The drift manifest records
  `thermal_metrics_endpoint` and `metrics_httpd_switch` at ops-library main
  `be348cdb`. See [metrics-httpd switch](services/metrics_httpd.md).

- `helpers.rust_release`: an `Install` that only validated an installed
  version (`Install.validated`) still skips `prune_releases(after=[...])`
  when it failed, but no longer counts as a change that reruns the prune, so
  a converged deploy of a pinned release plans no mutating operation.

- Size cap on the shared layer raised from 1,500 to 1,650 code lines (owner
  decision 2026-10-21), to make room for `helpers.rust_release`, which all
  Rust ports share; the shared layer is at 1,633 code lines. See
  [development](development.md#size-cap-on-the-shared-layer).

- New helper `ops_deploy.helpers.rust_release` (`install_release`,
  `pin_release`, `prune_releases`), the pyinfra side of ops-library's
  `rust_release_binary` role (ops-library `rust/PLAN-foundation.md` 6.3,
  slice F4). It manages pinned Rust release binaries under
  `/opt/<crate>/<version>/` with `.archive-sha256` and the
  `.pins/<consumer>`/`.pins/<consumer>.previous` pins, writing the same files
  with the same bytes as the role and making the same pin moves and prune
  decisions (`protect`, unknown live state, fail closed). The decisions are
  ops-library's `plugins/filter/rust_release.py`, vendored byte for byte as
  `helpers/templates/rust_release.py.txt` and checked by
  `tests/test_ops_library_drift.py`, which also records the role
  `rust_release_binary` at ops-library main `d8cac44c`. The host steps run as
  `/usr/bin/python3 -I -` with the script on stdin. No service uses the
  helper yet, so no deploy changes. `tests/test_rust_release.py` compares the
  helper with the role on twin trees when `OPS_LIBRARY_PATH` and
  `ansible-playbook` are available.

- `graphyard` core: select the agent implementation, the port of
  `graphyard_deploy`'s `agent_rust.yml` and `agent_verify.yml` (ops-library
  `08faab6a`, graphyard `agent-rs/PLAN.md` 8.3). New `GraphyardConfig` fields
  `agent_impl` (`python` | `rust`, default `python`), `agent_rust_version`,
  `agent_rust_sha256`, `agent_rust_release_url`, `agent_rust_local_archive`,
  `agent_rust_install_root` (`/opt/graphyard-agent`) and
  `agent_rust_keep_versions` (`3`), validated like the role's settings. A
  pinned release is installed after the migrations with either
  implementation, validated as the service user (`--version`,
  `--check-schema`), selected by the drop-in
  `graphyard-agent.service.d/agent-impl.conf` (the role's template, vendored
  in `tests/parity/ansible`), verified by `/proc/<pid>/exe` (Rust) or argv
  (Python) after the restarts, and old versions are pruned after that check.
  The module `services/graphyard/agent.py` and its host script
  `files/agent.sh` are ported from nyxmon's, which stays unchanged.
  `agent-rs/target/` joins `SOURCE_EXCLUDES`. The default (`python`, no
  version) installs nothing; every run now adds one read-only check that the
  agent unit runs the venv's `manage.py start_agent`. The drift manifest
  records `graphyard_deploy` at ops-library main `6342a60c`.

- `django_site` (and so every site deployed through it): refuse a source
  `uv.lock` that locks certifi below 2026.10.19 or upstream pip below 26.2.2
  before any operation, and verify after the dependency sync, read-only and on
  every run, that the venv's certifi/pip meet those floors and that their
  bundles hold neither emSign ECC Root CA - G3 nor AAA Certificate Services
  (eMudhra/emSign CA compromise, GHSA-6q48-6c7w-9gw2). New helpers
  `ops_deploy.helpers.python_security.require_lock_floors` and `verify_trust`.
  A site whose source lock is stale now fails to deploy until the lock is
  updated in its source or a reviewed source revision with a current lock is
  deployed; nothing is added to environments without certifi/pip.

- Fail LiveKit, Loki and Graphyard runtime deployments before service changes when explicitly enabled replacement CA stores have not been prepared.

- Support optional prepared replacement container CA stores for LiveKit, Graphyard and Logyard without changing application images.
- LiveKit optionally binds a prepared managed Chrome distrust policy into Egress, with required-file preflight before application changes.

- Traefik routes no longer advertise HSTS `preload`: port of ops-library
  `abae172` (2026-10-19), checked against ops-library main `121564c4`
  (2.61.0). `stsPreload: true` is gone from the shared `traefik_route`
  template (nyxmon, fastdeploy, compose_app, toyweb), the native_app route,
  the route templates of archive, chesslab, delve, echoport, graphyard
  ingress, logyard ingress, recorder and work_app, and django_site's Wagtail
  route, as well as from the vendored role templates in
  `tests/parity/ansible`, which match ops-library main again. HSTS
  lifetimes, `includeSubDomains`, `forceSTSHeader` and all other headers are
  unchanged. No domain was submitted to the browser preload list.
  `tests/test_traefik_hsts.py` refuses `stsPreload` in any template and the
  service tests check each rendered route. In the drift manifest
  `graphyard_ingress_deploy`, `work_app_deploy` and `fastdeploy_deploy` get
  their main digests: `abae172` was the last unported change of each (the
  fastdeploy entries below ported the others; `3221e0c4` changed only a
  comment in its tasks, ops-deploy already reuses the deployed hash).
  `nyxmon_deploy` keeps its old digest (it also carries `13ca7465`, not
  ported), as does `minio_deploy` (its basic-auth hash reuse, `3221e0c4`;
  ops-deploy does not port the MinIO route).
  Operational effect: the next pyinfra deploy of a service whose live route
  still has `stsPreload: true` rewrites that route file once, exactly as an
  Ansible run with current ops-library would. Traefik's file provider picks
  the change up without a restart; archive, chesslab and echoport restart
  Traefik once for the changed route, as their roles' `reload traefik`
  handler does, and so does toyweb (the helper's default `restart="traefik"`).
  The run after that changes nothing.

- `fastdeploy`: `service_token_admin_users` (with
  `service_token_admin_initial_user` for the secret initial user) and
  `restore_policies` write FastDeploy's `SERVICE_TOKEN_ADMIN_USERS` and
  `RESTORE_POLICIES` (FastDeploy main `8faa9bd`, which refuses API token
  issuance and every restore without them). Each is written only when set, as
  compact JSON in single quotes in `.env` and `.env.shell`, byte-identical to
  the `fastdeploy_deploy` role of ops-library 2.59.0 (re-vendored
  `fastdeploy.env.j2`). The role's drift digest stayed at its old value
  until the HSTS preload change (ops-library `abae172`) was ported (see
  above). Invalid
  user names, buckets and prefixes fail the config.

- Pin the managed uv installer to 0.13.4 with verified Linux release checksums and refresh certifi to 2026.10.19 for the eMudhra trust incident. The updated `uv_install` mirror digest is from the paired incident ops-library branch; other digests retain their recorded source baseline.

- `jellyfin`: port of the `jellyfin_deploy` role (deploy only; with the
  `jellyfin_shared` defaults), checked against ops-library main `540ede2b`
  (2.56.0). `JellyfinConfig` mirrors the role's variables, except that the
  repository's distribution, release and architecture are configuration the
  deploy checks against the host's os-release and `uname -m` (mapped as the
  role maps its facts) before any operation. `deploy_jellyfin` keeps a
  dearmored keyring and downloads the key (with `curl` and `gpg`, which must
  be on the host then; checked while planning) only while it is missing or
  armored, writes the role's one-line `jellyfin.list`, refreshes the apt
  cache only before an install or after a repository change, installs
  missing packages without upgrading and never removes one
  (`--no-remove`), and treats an installed `jellyfin-ffmpeg*` (current
  `jellyfin` depends on `-ffmpeg7`/`-ffmpeg8`, which conflict with the
  role's candidates) as the ffmpeg pick; otherwise it picks the first
  candidate with `apt-cache policy` as the role's pick is written (while
  planning, or after the base install). It enforces the
  data, config and log directories and the configured media directories
  with exactly the configured mode (`chmod =<mode>` after a `stat` compare,
  so special bits are set and cleared as Ansible's `file` does),
  ships the role's Traefik template unchanged with the deployed bcrypt hash
  kept while it matches, never reloads Traefik or restarts Jellyfin, and
  ends with read-only port and HTTP checks. `mounts_required` (not in the
  role) stops the deploy before any change when a mount is missing. A
  converged host gets read-only operations only. `jellyfin_deploy` and
  `jellyfin_shared` added to the drift manifest.

- `gotosocial`: port of the `gotosocial_deploy` role (deploy only), checked
  against ops-library main `540ede2b` (2.56.0). `GotosocialConfig` mirrors the
  role's variables and `validate.yml` assertions; `deploy_gotosocial` ships
  the role's four templates unchanged and renders them as Ansible does, so
  `config.yaml` (`to_nice_yaml` over the settings merged with
  `extra_config`), the unit, the `gotosocial-admin` wrapper and the route are
  byte-identical to files Ansible rendered from the role
  (`tests/parity/gotosocial_deploy/`). The domain-layout marker guard refuses
  a recorded `host account-domain` pair other than the requested one (unless
  `allow_domain_layout_change`) while planning, before any change, and the
  pair is recorded after the health check, as in the role; a marker that is
  not a regular file is refused. A missing release is fetched, checksum
  verified and unpacked with `tar --no-same-owner` in a staging directory,
  then renamed into place; `config.yaml` goes through `secret_file` (the
  optional SMTP password only on stdin); GoToSocial restarts only when the
  `current` link, `config.yaml` or the unit changed, or when one of them is
  newer than the running process (microsecond start time against nanosecond
  mtimes); `/readyz` is checked only when started, in Python like the role's
  `uri` (no curl needed).
  Packages install only when missing; Traefik is never reloaded. A converged
  host gets read-only operations only. New owned systemd Docker fixture test
  (`tests/test_gotosocial_docker.py`): real install, second run without a
  change, refused layout change, and the role and the deploy taking turns
  without a restart. `gotosocial_deploy` added to the drift manifest.

- `vaultwarden`: port of the `vaultwarden_deploy` role (deploy only) and of
  its playbook's port preflight, checked against ops-library main `540ede2b`
  (2.56.0). `VaultwardenConfig` mirrors the role's variables;
  `deploy_vaultwarden` adds the vendor's apt repository (signing key
  downloaded once, `vaultwarden.list` as `apt_repository` writes it; the
  Ubuntu releases use the `bookworm` suite), installs `vaultwarden` and
  `vaultwarden-web-vault` when missing and requires a version for each,
  creates the data and log directories, and ships the role's env, drop-in
  and Traefik templates unchanged, so `/etc/vaultwarden.env` (through
  `secret_file`), the drop-in and the route are byte-identical to the
  role's. With SMTP configured, an existing `data/config.json` gets the
  role's SMTP settings merged in on the host (`files/smtp_config_sync.py`,
  request on stdin): every other key is kept, the file never leaves the
  host, and it is rewritten in `to_nice_json` layout only when a setting
  differs in value or JSON type (or fixed in place when only its owner or
  mode differ). Vaultwarden restarts only after a package install or a
  change to a file it reads; systemd reloads only for the drop-in; Traefik
  is never restarted. Package pins and the apt hold are not ported (the
  playbook sets none, so the deploy never touches either). `admin_enabled`
  comes from the secrets, as in the playbook. `vaultwarden_deploy` added to
  the drift manifest.

- `homelab`: port of the `homelab_deploy` role (deploy only; with the
  `homelab_shared` defaults), checked against ops-library main `540ede2b`
  (2.56.0). `HomelabConfig` mirrors the role's variables; `deploy_homelab`
  ships the role's `env.j2`, unit and Traefik templates unchanged, so the
  `.env`, unit and route are byte-identical to the role's, and the deployed
  bcrypt hash is kept while it matches (as the role since 2.49.1; Traefik is
  never restarted). `src/` (and `media/` when present) are synced without
  `--delete` with the role's excludes; `manage.py`, `pyproject.toml` and
  `uv.lock` are copied with the role's modes. A venv that does not run or
  runs another Python is removed and recreated with `uv venv`; `uv sync
  --frozen`, `migrate`, `collectstatic`, `add_default_services` and the
  recursive owner fix run only when a change or a read-only probe calls for
  them, so a converged host gets no mutating operation. The default-services
  probe runs the command with SQL and file-storage writes refused inside a
  rolled-back transaction. `db.sqlite3` keeps the role's `0644`. The
  playbook's `uv_install` runs only with `uv=UvInstallConfig()` (graphyard's
  precedent); otherwise a missing uv fails the deploy before any Python
  step. `django_secret_key` must be a value systemd and bash read alike.
  `homelab_deploy`, `homelab_shared` and `uv_install` added to the drift
  manifest.
- `homelab`: the planning probes that run Python as the service user
  (venv `python --version`, `uv sync --check`, `migrate --check --plan`,
  `collectstatic --dry-run`, the default-services probe; also when probed
  again) run with `PYTHONDONTWRITEBYTECODE=1`. An existing service user whose
  primary group is not `group` wrote bytecode caches with that group while
  planning, so the next run's ownership probe planned a `chown` on a converged
  host. Steps that change the host, the unit and `.env` are unchanged (the
  role's end state); the owner fix stays before the Python steps, as in the
  role. Regression tests cover the probe environment and that an ownership
  and route repair runs no Python as the service user.

- `thermal_monitoring`: port of the `thermal_metrics_exporter` and
  `thermal_metrics_endpoint` roles (checked against ops-library 2.56.0
  `540ede2b`; both roles unchanged since `49d2f168`) and the play around
  them: the exporter, HTTP server script and three units byte for byte from
  the vendored role templates, the endpoint bound to `tailscale ip --4`, the
  htpasswd entry checked against the password on the controller and written
  through `secret_file` only when it does not verify (a verifying file only
  gets its owner and mode enforced), restarts only on
  change, the collector run while the metrics file is missing or the
  collector changed, the role's timer re-arm and armed check. A converged
  host gets read-only operations only. Both roles added to the drift
  manifest.
- `_nyxmon_json_metrics`: the shared json-metrics Nyxmon check upsert of the
  private host monitoring playbooks (`tasks/upsert-nyxmon-json-metrics-check.yml`)
  as a step for deploys: the database privacy guard (database and sidecars
  regular, owned by the Nyxmon user, `0600`), a digest probe that needs no
  secret, and the task's upsert (ambiguous rows and processing leases
  refused, umask 077, `BEGIN IMMEDIATE`, 7 retries 5 s apart) with the
  check data, which holds a monitor login, only on stdin: never in argv or
  the environment of the Nyxmon user's process.

- No check payloads on command lines or in the environment of user-switched
  commands. `nyxmon_site_checks`, the `echoport` Nyxmon check and the
  `weeknotes_home` Nyxmon checks passed their check list as
  `NYXMON_CHECKS_JSON=...` in `runuser -u nyxmon -- env ...`, so it was in
  the process list (`/proc/<pid>/cmdline`, readable by every local user)
  while the command ran, in pyinfra's debug output and in the Nyxmon
  process's environment. The checks now reach the scripts as JSON on stdin,
  in the planning probe, the upsert and the repeated probe alike; the
  scripts read `sys.stdin` instead of `NYXMON_CHECKS_JSON`. None of today's
  checks holds a credential, but `nyxmon_site_checks` accepts any check
  `data`, which can carry a monitor login. Consumers that run
  `files/site_checks.py` themselves must feed the checks on stdin.
  `helpers.probes.probe` and `verify_probe` take `stdin=` for this.
- Fact stdin is redacted in pyinfra's logs. pyinfra prints a fact's
  arguments, `_stdin` included, in its debug output ("Loaded fact ..."), so
  `compose_app`'s planning probes (`stdin_probe`: env-file render check,
  `json_key_copy`, `http_json` and qBittorrent preference probes, host
  secret owners) logged their request, base64 only, credentials included,
  with `--debug`. Fact stdin now goes through
  `helpers.probes.stdin_arguments`, whose `StdinLines` carrier prints as
  `<stdin redacted>`; tests capture the debug log and require it.
- New guard `tests/test_become_environment_secrets.py` (part of `just test`),
  the counterpart of ops-control's and ops-library's guards of the same name:
  a static scan that fails on pyinfra's `_env`, on secret-looking or payload
  (`*_JSON`, `*_DATA`, `*_SPEC`) names in the environment dicts of functions
  that build a user-switched command (`runuser`, directly or through a
  helper), and on such names assigned on a command line by `env`,
  `docker exec -e`, `systemd-run --setenv`/`-E` or `sudo`/`su`/`runuser`/
  `setpriv`/`doas` in Python strings, shell scripts and templates. The
  allowlist is explicit and empty. Audit of the whole package found no
  password, token or key on a command line or in another user's
  environment: secrets already travel on stdin or in 0600 files, and host
  scripts read them there and export them only to the program that uses
  them (Redis `REDISCLI_AUTH`, the FastDeploy backup's `PGPASSWORD` for
  `pg_dump` as `postgres`, as ops-library's role does, the Graphyard
  bootstrap user, Django admin users).

- `infra.certbot_dns`: port of the `certbot_dns_deploy` role as of
  ops-library 2.51.0 (checked against main `540ede2b`, 2.56.0; the frozen
  2.48.1 reference predates the stray-dir removal). `CertbotDnsConfig` and
  `deploy_certbot_dns(cfg, secret)` install certbot and the `gandi` or
  `rfc2136` plugin, write the provider credentials (`secret_file`, root
  `0600`) and the deploy hook byte for byte as the role's templates, keep
  `certbot.timer` running, switch the lineage with `certbot reconfigure` when
  its authenticator differs, drop the old provider's settings and remove its
  unused credentials file after the role's `grep -l` scan, and delete listed
  `stray_config_dirs` only after the role's vendored `certbot_stray_guard.py`
  accepts them. A read-only probe (renewal configuration, live links,
  archive, certificate dates, names and key type through `openssl`) makes
  certbot 2.9's renewal decision while planning, so `certonly` (the role's
  argv) runs only when certbot would act and a converged host gets no certbot
  command and no mutating operation; steps that depend on an earlier step of
  the same run check again on the host. A guard refusal fails before any
  change. New read-only checks `single_lineage` (symlinked `renewal/*.conf`
  entries count, as certbot renews them) and `consumer_units` port a consumer
  playbook's post tasks. `config_dir` accepts only `/etc/letsencrypt` (the
  role's certbot commands pass no `--config-dir`); a renewal configuration
  configobj might read otherwise (duplicate keys, stray lines, inline
  comments) counts as due. Templates vendored for parity,
  `certbot_dns_deploy` added to the drift manifest and the guard to its
  vendored files (keys now relative to the package); `infra/files` is
  excluded from ruff and mypy like `services/*/files`. Tests: fake connector,
  the host script on temp trees, and an owned Docker fixture with real
  certbot (no network) whose own decision the probe must match.

- `work_app` and `nyxmon` backups: the SQLite copy follows ops-library
  2.53.0's SQLite runners. Every `sqlite3 .backup` passes `.timeout 30000`
  first (a committing writer is waited for instead of failing with "database
  is locked"), and a copy counts only when `PRAGMA integrity_check` prints
  exactly `ok` (a failed copy is removed). `work_app` keeps its
  `sqlite_retries` attempts 2 s apart and the offline fallback for a failing
  `.backup`; the offline copy is checked after the service is started again,
  and a hot copy that fails its integrity check fails the backup without
  stopping the service. `nyxmon` (`use_sqlite_backup`) retries up to 3 times
  5 s apart, as the role now does. CI installs the `sqlite3` CLI for the new
  real-`sqlite3` tests (`tests/test_sqlite_backup_scripts.py`).

- `livekit`: port of the `livekit_deploy` role (LiveKit SFU and Egress) on
  `compose_app`. `LivekitConfig` maps the role's inputs onto one Compose
  project (`livekit`, containers `livekit-server` and `livekit-egress`, host
  network with a reason, Egress `SYS_ADMIN` and 1 GiB `/dev/shm`, the two
  config files bind-mounted read-only, `livekit.yaml` root `0600`,
  `egress.yaml` root `0640`); images are digest-pinned by the consumer.
  `deploy_livekit` then writes the role's Traefik route byte for byte (one
  public router with the forwarded-header middleware) without restarting
  Traefik. A converged host gets no mutating operation and no container
  command; a changed config file restarts only its reader; an image bump
  recreates through `up`; the role's `down` + `up` restart and Traefik
  restart are gone. The switch from role-written files applies once (both
  containers recreated, then their config readers restarted). Secrets
  (`api_key`, `api_secret`, `redis_password`, `s3_access_key`,
  `s3_secret_key`) must be set; an empty Redis password is refused instead
  of omitted. Role templates vendored for parity; `livekit_deploy` added to
  the drift manifest.

- `compose_app`: `SecretKeyed` config-file mappings (one entry whose key is
  a secret); a config mapping that has a `secret` key among other keys is
  now data instead of a refused reference; `HttpCheck.retries` (default 10,
  unchanged behaviour); `user: root` without a `users` entry for root-run
  apps (root in `users` is refused; an Echoport target of such an app
  defaults `restore_owner` to `root:root`).

- `fastdeploy`: port of ops-library 2.49.0's root-owned runner layout. The
  services root is `root:root 0755` and fastdeploy-owned leftovers below it
  (older Ansible deploys chowned the whole site, root-run backup scripts
  included) get owner root and lose the `fastdeploy` group;
  `/usr/local/libexec/fastdeploy` is created `root:root 0755`. The restore
  writes the services root `root:root` and, with the re-vendored
  `sudoers_blanket_check.py`, no longer restores sudoers rules naming scripts
  below the FastDeploy site. `tests/parity/ops_library_roles.json` records the
  new `fastdeploy_restore`; `fastdeploy_deploy` kept its old digest until
  the HSTS preload change (ops-library `abae172`) was ported (see above).

- Traefik backup now captures the whole dynamic route-config tree by default,
  matching ops-library 2.48.1 coverage and metadata flags. Source modes are kept
  under a private container; archives and fetched copies stay `0600`. Missing,
  overlapping, symlinked or special dynamic sources refuse, and copy failure cannot
  proceed to packing/fetching. Dynamic-route restore and dry-run validation are
  not implemented; existing ACME-only restore/transaction guards are unchanged.
  No private registration or live qualification is included.

- Traefik backup fixes: the archived `dynamic/` directory is reset to
  `root:root 0700` after copying instead of inheriting the source directory's
  owner and mode (setuid/setgid bits included, which GNU `chmod 0700` would keep
  on a directory); `link/` and `link/.` spellings of a symlinked backup root or
  dynamic source now refuse; and source/root overlap is also checked after
  resolving symlinks on the host (GNU `realpath -m`) before anything is written.

- `zellij_ingress`: port of the `zellij_ingress_deploy` role. Writes only
  `/etc/traefik/dynamic/zellij.yml` (`root:root 0644`, directory ensured
  `0755`) from the role's template shipped unchanged, so the file is
  byte-identical to the role's: routers `zellij-secure` and `zellij-http`,
  both restricted to `Host` plus the `ClientIP` allowlist, the
  `zellij-redirect-target` temporary redirect (`permanent: false`) to a fixed
  URL and `noop@internal`, no backend. Disabled is a no-op (nothing is
  removed). Unlike the role, nothing reloads or restarts Traefik; its file
  provider watches the directory. Host name, target URL (http(s), no
  credentials, query, quotes or `$`), entry points, resolver, allowlist and
  route path (directly in the dynamic directory) are checked before any
  operation. `tests/parity/ops_library_roles.json` now records the role.

- Add `nyxmon_site_checks`: one Nyxmon service row and its `http`,
  `json-metrics` and `tcp` health checks, upserted in Nyxmon's SQLite
  database as the Nyxmon user (`python3 -I`), the pyinfra counterpart of
  site-check provisioning playbooks. Same comparison and writes as those
  playbooks (type, URL, interval, sorted-JSON data and the `disabled` flag;
  an update re-enables the check and resets `status`, `next_check_time` and
  `processing_started_at`), decided while planning by a read-only check
  mode, so a converged database gets no mutating operation. Optional
  `require_literal` stops the run before any write when a deployed file
  lacks a literal. Intended differences: umask 077, `BEGIN IMMEDIATE`, and
  `mode=rw`/`mode=ro` URIs that never create a database file. Data keeps its
  JSON types exactly; non-JSON values, control characters and backslashes
  are refused before any connection.

- `ops_deploy.base`: `deploy_ssh_guard` and `SshGuardConfig`, a port of
  ops-library's `ssh_guard_deploy` role (fail2ban jail for sshd and an sshd
  hardening drop-in). Both files are byte-identical to the role's templates
  (vendored under `tests/parity/ansible`). fail2ban is restarted only when
  the jail changed; a changed drop-in is checked with `sshd -t` and, when the
  check fails, removed before the deploy fails, so ssh is reloaded only for a
  configuration sshd accepts. The role's asserts are config validators, and
  rendered values refuse line breaks and other control characters. Unlike
  the role, the fail2ban restart is not deferred behind the drop-in check,
  and only a failing check (not a failed write) removes the drop-in. Linux
  with systemd and apt only. `tests/test_base_ssh_guard_docker.py` runs it
  against real sshd, fail2ban and systemd in an owned container (skipped
  without one).

- Add `ops_deploy.base.dpkg_arch_remove` (`DpkgArchRemoveConfig`,
  `deploy_dpkg_arch_remove`), a port of ops-library's `dpkg_arch_remove`
  role: drops the configured foreign dpkg architectures (default `i386`) and
  updates the apt cache, after strict reads of the foreign architectures and
  installed packages. A host without a foreign target gets no operation; a
  target architecture that still has installed packages fails the deploy
  before any change, listing them. Intended difference from the role:
  `purge_packages`/`autoremove` (package removal) are refused when the config
  is built instead of being implemented.

- Add the `journald_config` base deploy (`JournaldConfig`,
  `deploy_journald_config`), a port of the ops-library role: one drop-in,
  byte-identical to the role's template, present or absent, the role's value
  checks and ordered extra settings. journald restarts only when the drop-in
  changed (owner and mode included) or was removed, and `journalctl --flush`
  follows only a written persistent drop-in; a converged host is left alone.
  A symlinked drop-in is replaced or unlinked, never followed; a directory or
  other special file in its place is refused (file types are read in the C
  locale, so non-English hosts work too). With `state="absent"` the
  settings are ignored, as in the role. No retention sizing, vacuum or
  journal deletion. Covered by fake-connector
  tests, a parity test against the vendored role template and an opt-in real
  systemd Docker fixture test (`docs/base.md`).

- Add a standalone read-only Native venv metadata inventory probe with bounded
  trust/classification and Docker fixture coverage. A matching metadata
  candidate does not authorize execution, adoption, installation or deletion;
  PyPI source dispatch, hooks, interpreter/content trust and liveness remain
  separate prerequisites. Mixed missing/extra/older inventory drift stays
  different even when another Python/package declaration is newer.

- `compose_app`: an `echoport` part registers the app's Echoport backup
  target (SQLite database plus listed files, directories and `HostSecret`
  files; default unit and owner from the app). Paths are checked before any
  operation; host secrets a restore handed to `restore_owner` go back to root
  `0600` on the next deploy. The five copies of `echoport_target.py`
  (archive, chesslab, opaq_app, weeknotes_home, work_app) are one shared
  script in `services/_echoport`. Behaviour changes for those services:
  `schedule_required` is now set on every registered target (Echoport
  migration 0008 is required; targets registered without it, such as
  opaq_app, weeknotes_home and work_app, update that one field on their next
  deploy, while archive and chesslab already set it), and archive and
  opaq_app pass their parameters as `PARAMS` instead of an environment
  variable.

- `delve`: Delve's server ad analysis, mirroring ops-library 2.48.0's
  `delve_deploy` (`delve_smart_skip_analysis`). New `DelveConfig` fields
  `smart_skip_analysis` (default off; off renders nothing new, so existing
  deploys are unchanged), the profile (`smart_skip_analysis_profile_src`,
  copied to `<config_dir>/smart-skip-analysis-profile.json`), the media
  directory (`delve:delve 0700`, an own `ReadWritePaths` line outside
  `data_dir`), disk cap, ffprobe/ffmpeg paths, apt `ffmpeg`, the voxhelm and
  detector origins with their secrets `voxhelm_token` and `detector_api_key`
  written to their own `root:delve 0640` files (never into `delve.env`), and
  the optional timeouts. The secrets must be single lines of at least 32
  characters and not `CHANGEME`, checked before any operation; the detector
  API key must also be at least 32 of `A-Z a-z 0-9 . _ ~ + / = -`
  (`DETECTOR_API_KEY_PATTERN`; llama-server skips key-file lines starting
  with `#`). The vendored `delve.env.j2` and `delve.service.j2` follow the
  role.

- Add the minimal native_app release/TOML/custom-unit and route-only runtime,
  with canonical rendering, restart/resume markers, stable routes and
  read-only preflight checks. Release preflight refuses unsafe ownership/write
  permissions before version execution and classifies undecodable tracked
  drift for verified repair. Package-manager sources remain deferred.

- Django-site database workers with resumable per-unit restart gates, uv
  transport environment, controller Python-pin assertions, optional env
  references and opt-in cache ownership repair. Existing site defaults stay
  unchanged; source sync preserves worker launchers.

- Preserve Django sites' existing `venv` aliases even without fish, and exclude
  controller Ruff caches from source sync. A canonical conversion no longer
  deletes the Wagtail-origin alias or deploys local lint-cache files. Preserve
  existing in-tree PostgreSQL media permissions; create missing media with
  the origin mode 0755 and refuse symlink/file substitutes.

- Add local PostgreSQL Django sites without shared-server management, Wagtail
  route/security preservation, required static paths, and resumable bootstrap
  step groups with secrets on stdin. SQLite defaults remain unchanged.

- `django_site`: an optional Next.js standalone frontend (`NextStandalone`:
  its own unit and `next.sh`, `npm ci` and `next build` gated on the source
  and a build-environment stamp, the middleware installed from a source file,
  purged public directories, a read-only legacy-code guard; the route sends
  its path prefixes to it at priority 200). Also: `BootstrapSuperuser`
  (`createsuperuser` when missing, the password set once), `app.env_dir`,
  `media.private_root` and data directories outside the site (`0750`),
  `steps.migrate_args`, `route.name` and `route.backend`, `hardening:
  "strict"`, typed public URL checks and a CSRF check (`checks.public`,
  `checks.csrf_path`), `Joined` env values, `Secret.strip`, `min_length` and
  `equals`, and `env.url_paths` (admin path secrets checked before any
  operation). A step group's `source` trigger now means the source changed
  (or a pending marker is left), not a dependency change alone. The launchers,
  the `venv` link and the frontend's middleware and purged directories are
  always excluded from the sync. A deploy stops before any change when the
  site holds markers of the old split-site module. marina's and heis's files
  render byte for byte as before. The split site's module (never merged) is
  replaced; its files and their differences are documented in
  [django_site](services/django_site.md), and an equivalence test runs its
  scenarios through the vendored old module and django_site.
- compose_app: typed steps `http_json_settings` and `http_json_items` for an
  app's JSON API (Servarr: host settings, root folders, download clients,
  Prowlarr applications and indexer proxies). Declarative: a read-only probe
  while planning, an apply only on drift, a verifying second read; items are
  created from a schema entry or corrected in place and never deleted;
  Servarr `fields` lists and tag labels are handled; masked write-only values
  are tracked by digest on the host. API keys may be `HostSecret` files read
  on the host. Config files may carry `{"env_var": NAME}` YAML leaves
  (`!env_var NAME`, for Recyclarr).

- New service `ops_deploy.services.compose_app`: one deploy for the Docker
  Compose apps, configured per app with a typed `ComposeAppConfig` (users,
  groups, directories with setgid modes, required mounts and paths, external
  networks, env files and config files with `Secret`, `HostId` and
  `HostSecret` values, `ComposeService`s with the keys the fleet uses and
  nothing passed through, a route, typed API steps, checks, legacy paths). It
  renders the compose file (long binds with `create_host_path: false`,
  loopback ports, `$` escaped, a provider's dependents with `depends_on`
  healthy and `restart: true`), single-quoted env files (completed on the host
  by `files/compose_host.py` when they hold a host secret or id; a host secret
  is created once and an existing one adopted unchanged) and a oneshot unit
  with `ExecReload` and `RequiresMountsFor=`. Images must be pinned by digest
  and are pulled only when missing. Every decision is made while planning
  from read-only probes and an applied stamp (`applied.json` and `pending` in
  `/var/lib/ops-deploy/<service>/`, root-only), so a converged host gets no
  mutating operation, an interrupted or failed run is finished by the next,
  only the services whose inputs changed are recreated (`systemctl reload`),
  the readers of a changed config file restart, a unit-only change touches no
  container, and a namespace provider's dependents are stopped before it can
  be replaced and start only once it is healthy. Typed steps:
  `qbittorrent_preferences` (qBittorrent 5.2's 204 login, the temporary
  password bootstrap, preferences by drift, no secret in the output) and
  `json_key_copy`. Read-only checks: the port preflight before any change,
  running and healthy services, shared network namespaces, ports listening on
  their address only. `remove_compose_app` (`ComposeAppRemoveConfig`) keeps
  the data. Its route has no router on the HTTP entrypoint. Documented in
  [compose_app](services/compose_app.md) with the
  torrent switch and a worked *arr example; torrent is its first consumer.
- New service `ops_deploy.services.shared_tree`: a group-writable setgid tree
  (ops-control's `media_storage`) with a plan-time-gated, idempotent repair.
- `helpers.traefik`: `TraefikRoute.internal_only` renders one internal
  router (`<name>-int`, ClientIP ranges; `-http` with the same rule) and no
  external one; compose_app's `access: internal`. Shared layer: 1,413 of
  1,500 code lines.
- `docker_install`: the apt cache update after a changed Docker repository
  is decided while planning, so a converged dry run (`pyinfra-check`) no
  longer lists it.

- `services/heis` is removed, with its tests, the vendored `heis_deploy`
  templates, its smoke and page, and `tests/test_django_site_equivalence_heis.py`:
  heis production and staging run django_site since 2026-10-16. The
  django_site smoke now deploys heis's shape from nothing.

- `django_site` makes the service group the primary group of an existing
  user that has another one (heis's user was created by the Ansible role
  with `users`, so the files it wrote had that group and every run repaired
  their ownership again): `usermod -g`, then a `chgrp` of the user's own
  files with the old group in its home and the site (`find -xdev`), with the
  old group kept in `~/.ops-deploy-regroup` until the move succeeded. The
  deploy stops before any change when `usermod`'s own move would touch
  files of other owners or other mounts in the home. Both steps are marked
  as owing the unit's restart and fold into the run's one restart; a user
  with the right group changes nothing.
- `django_site` keeps its markers (pending, restart, step groups, the
  regroup state) in `/var/lib/ops-deploy/<service_name>/` (`root:root 0700`,
  created with the first marker) instead of the service user's home, where
  the user could have planted a symlink that root's `touch` or write would
  follow. The usermod step also stops when the user's home in passwd is not
  the configured one.

- `django_site` takes heis's shape: `apt_packages` (installed before the
  user), `StepGroup.after` (`"migrate"` runs a group before `collectstatic`,
  like heis's content reconcilers; group markers are cleared by
  "Clear <group> marker") and the route's `canonical_redirect_regex`/
  `canonical_redirect_replacement` (heis's permanent redirect to the
  canonical host). `tests/test_django_site_equivalence_heis.py` runs every
  `test_heis.py` scenario, staging and production shape, through both
  modules. `services/marina` is removed (marina runs on django_site since
  2026-10-16), with its tests, parity templates, smoke and page; the
  django_site smoke now switches heis from `services/heis`.

- New service `ops_deploy.services.django_site`: one deploy for the
  Django/Wagtail sites, configured per site with a typed `DjangoSiteConfig`
  (source, app, SQLite database, local media, `.env` entries with `Secret`
  references, management-command `StepGroup`s with triggers and markers,
  `EnsureSuperuser`, the route with a required `public_reason`, local
  checks). It writes one canonical file set for every site: a single-quoted
  `.env`, a launcher that sources it and `exec`s gunicorn, the classic unit
  with `Group=` and `RestartSec=5`, the classic route and fish config, each
  with a "managed by" header. Markers in the home directory
  (`~/.ops-deploy-pending`, `~/.ops-deploy-restart-<unit>`) make the next run
  finish what a failed one left undone; a converged run changes nothing.
  `required_secret_keys` follows from the config. Switching marina from
  `services/marina` rewrites `.env`, `gunicorn.sh`, the unit, the route and the
  fish config once and restarts marina once; the differences are listed in
  [django_site](services/django_site.md). `services/marina` stays until the
  transitional equivalence test (every marina scenario through both modules)
  is removed. New dev dependencies python-dotenv and django-environ: the
  `.env` values are read back by the real parsers in the tests.

- `graphyard`: ports of `graphyard_deploy`, `graphyard_vector_deploy`,
  `graphyard_ingress_deploy` and `graphyard_auth_bootstrap_deploy` with the
  playbooks around them (`ops_deploy.services.graphyard`: core, Vector,
  ingress, auth bootstrap and the stack). Templates are shipped unchanged and
  byte-identical (`tests/test_graphyard_parity.py`; role digests recorded at
  ops-library 94047183). Secret files (env, compose, metric specs, Vector
  fragment) are written with `secret_file`; credentials reach the host on
  stdin only (the InfluxDB v1 login is created through InfluxDB's HTTP API,
  not `influx v1 auth create --password`; env-file secrets that bash would
  read differently are refused). Steps are skipped when the host already
  matches: the InfluxDB v1 login, bucket retention and static files are
  probed, the metric collection specs are compared by digest, and the auth
  bootstrap (a deploy-time reconcile) checks the Django user and Grafana's
  admin password on the controller and resets only on a difference (`grafana cli --password-from-stdin`). The core takes a
  git source (`source_commit`). `logyard.vector.env_line` (was `_env_line`)
  is shared by both Vector producers.
- Graphyard and Logyard share the Grafana tree in Graphyard's site under one
  ownership rule: Logyard owns its datasource file and `dashboards/logyard`
  (`root:root`), Graphyard everything else. Graphyard's ownership step skips
  Logyard's paths (`GraphyardConfig.foreign_paths`) and Logyard's deploy no
  longer sets the shared `datasources/` and `dashboards/` directories to
  root, which ended the role's ping-pong (an owner change and a Grafana
  restart after every deploy of the other). The Graphyard sync keeps
  Docker's `dashboards-json` mount point, which the role's sync deletes
  (detaching Grafana's dashboards until it restarts).

- `nyxmon`: the Rust monitoring agent is ported (the role's `agent_rust.yml`
  and `agent_verify.yml`, ops-library 2.32.0). `agent_impl` accepts `python`
  and `rust`. The new `agent_rust_version`, `agent_rust_sha256`,
  `agent_rust_release_url` (with a `{version}` placeholder),
  `agent_rust_local_archive` and `agent_rust_keep_versions` take the role's
  defaults and are checked like the role checks them. A pinned release is
  downloaded (or uploaded) and must have the pinned sha256 and hold only the
  regular files `nyxmon-agent` and `LICENSE`. It is installed root-owned to
  `/opt/nyxmon-agent/<version>/` and validated with `--version` and
  `--check-schema` as the service user. A rejected fresh install is removed
  again, and an installed version from another archive stops the deploy.
  `rust` writes the role's `agent-impl.conf` (vendored, compared byte for
  byte), `python` removes it; a switch restarts only `nyxmon-monitor`, and
  `.previous-version` keeps the rollback target. The agent check follows the
  selected implementation, and old versions are pruned after it. The host
  steps are `services/nyxmon/files/agent.sh`; the new smoke test
  `tests/smoke/test_nyxmon_agent_smoke.py` runs it on the smoke VM against
  bad archives, failing candidates and the pruning rules.
- Git source: `ops_deploy.core.git_source.fetch_source` fetches a service's
  code from its git remote at a branch, tag or full commit (default: the
  remote's default branch) on the controller, with the operator's own git and
  SSH setup, into a fresh directory that the deploy syncs like a checkout;
  hosts need no git credentials. It fails closed on a missing ref, a name
  that is both a branch and a tag, another commit than asked for or a file
  that is not byte for byte its committed blob (attributes and filters are
  switched off; LFS and submodules are refused), and refuses repository URLs
  with credentials. `MarinaConfig` and `HeisConfig` gain
  `source_commit`; their deploys end with `record_source` (new in
  `ops_deploy.helpers`), which keeps the commit in
  `<site>/.ops-deploy-source` (removed for a local working tree), so a re-run
  of the same ref changes nothing. See [Git source](concepts/git-source.md).

- `traefik_deploy`: the log rotation file follows ops-library 2.39.2: Traefik
  gets `SIGUSR1` after `access.log` is rotated (the old
  `systemctl reload traefik || true` did nothing, so the renamed file kept
  growing), and `traefik.log` is rotated with `copytruncate`. The role's
  template is vendored and compared byte for byte for several configs, and
  `traefik_deploy` joins the roles `tests/test_ops_library_drift.py` watches.
- Ports caught up with ops-library main (fd6b4cf1), ops-control main and the
  live hosts:
  - `fastdeploy`: the deploy removes the retired wildcard rule
    `/etc/sudoers.d/fastdeploy` instead of installing it (`fastdeploy_deploy`
    2.35.0); `templates/sudoers.j2` and its vendored role template are gone.
    The restore never brings back retired services and runners
    (`fastdeploy-self`, `fastdeploy-self-playbook.yml`, `apt_upgrade_local`,
    `apt_upgrade_staging`) or retired sudoers files, and restores another
    sudoers file only when the role's `sudoers_blanket_check.py` (vendored
    under `files/`) passes it, so no `deploy ALL=(root) NOPASSWD: ALL` rule
    comes back from an older archive (`fastdeploy_restore` 2.35.0).
  - `fastdeploy` and `nyxmon`: a changed Traefik route no longer restarts
    Traefik (ops-library 2.31.47); its file provider loads the change.
  - `nyxmon`: `agent_impl` mirrors the role's `nyxmon_agent_impl`: with
    `python` the Rust agent drop-in `agent-impl.conf` is removed and a
    read-only check proves the monitor runs the venv's `start-agent` (the
    role's `agent_verify.yml`). Installing and selecting the Rust agent
    followed later (see the `nyxmon` entry above).
  - `work_app` restore: `safe_snapshot_delete` defaults to `False`; the
    pre-restore copy is kept and its path reported (ops-library a811bc16).
  - `tests/test_ops_library_drift.py`: with `OPS_LIBRARY_PATH` set, fails
    when a vendored role file or a mirrored role changes in ops-library
    (digests in `tests/parity/ops_library_roles.json`). See
    [Testing](concepts/testing.md#drift-from-ops-library).
- echoport and archive no longer use the MinIO root credentials, following
  ops-control's `deploy-echoport.yml` and `deploy-archive.yml`.
  `EchoportConfig.minio_account` (`MinioAccount`, default `echoport-retention`)
  ports `minio_deploy`'s `backup_account` include: the policy
  `backup-echoport-retention` (the role's template, vendored for parity:
  list, read and delete in the whole bucket, no writes) and the user
  `bk-<sha256(name)[:17]>` are created or updated through root's MinIO admin
  alias `local` (required: `mc admin info local` must succeed first), only
  when a probe finds them missing or different; the cleanup user's `mc` alias
  then uses that account (`minio_access_key` is refused with an account,
  `minio_secret_key` needs 32 to 40 characters). archive's `MinioBootstrap`
  drops `root_env_file` for `admin_alias` (`local`): probe and bootstrap make
  their admin calls through it after the same required check, the app secret
  and the app's alias (JSON for `mc alias import` into a temporary mc
  configuration) reach the bootstrap and the media migration on stdin, and
  `minio_root_user`/`minio_root_password` are refused. No script puts
  credentials into `MC_HOST_*` any more. `minio_deploy` joins the roles
  `tests/test_ops_library_drift.py` watches.
- Commands no longer depend on the SSH user's login shell. Root's on macmini
  and staging is fish, which halves backslash pairs inside single quotes, so
  the weeknotes_home env loader (`python -c` with a regex) crashed live with
  `re.PatternError`. The loader is now a file the deploy installs
  (`/home/weeknotes-home/env-exec.py`, run with `python -I`), and the
  FastDeploy restore builds its pgpass escapes without backslashes in the
  script. `run_deploy_fake` fails any deploy test that would send a command
  fish reads differently (`fish_unsafe` on the exact `wire_command`, also for
  `_if`-gated operations), and `tests/test_remote_shell_execution.py` runs
  generated commands through real bash and fish. The smoke VM gives root the
  fish login shell (`smoke/provision.sh`); smoke checks go through `sh`
  (`SmokeHost.run`).
- Strict probes (`ops_deploy.helpers.probes`): migrations, static files,
  dependency (`uv sync --check`/`--dry-run`), admin, wiring, MinIO, Nyxmon and
  FastDeploy probes of archive, chesslab, echoport, fastdeploy, heis, logyard,
  marina, nyxmon, opaq_app, weeknotes_home and work_app no longer read an
  error as "not current". States normal before a first deploy are explicit
  answers; a failed probe runs the step it gates and then probes again
  ("Probe again: ..."), failing the deploy if the probe still fails. See
  [Deploy helpers](concepts/helpers.md#strict-probes-ops_deployhelpersprobes).

- `ops_deploy.services.nyxmon` and `ops_deploy.services.fastdeploy`: backup,
  restore and removal, ports of the `nyxmon_backup`/`_restore`/`_remove` and
  `fastdeploy_backup`/`_restore`/`_remove` roles. Archives and snapshot
  directories have the roles' layout and metadata, so either tool restores
  the other's backups. Backup and restore each run as one bash script on the
  host, which keeps the roles' structure: services always restart after a
  backup, and a failed restore puts back the safety copy or safety backup and
  still fails. The FastDeploy database password reaches the host on stdin
  only. Removals need `confirm`, only act on what exists and change nothing
  on a second run. Shared pieces live in `ops_deploy.services._lifecycle`,
  outside the size-capped layer. Fake connector tests and two lifecycle smoke
  tests; see [nyxmon](services/nyxmon.md) and
  [fastdeploy](services/fastdeploy.md).

- `ops_deploy.services.echoport`: `deploy_echoport`, a port of the
  `echoport_deploy` role (rsync method, uv) plus the steps ops-control's
  `deploy-echoport.yml` runs around it (loopback listener check, Nyxmon
  health check upsert). Ships the role's templates unchanged, so the env file,
  unit, Traefik route and staging refresh script are byte-identical. The
  service user's crontab is edited in Ansible's `cron` format, so the two
  tools never add a second copy of a job. migrate runs when code changed or a
  migration is pending; the admin account, the cleanup user's `mc` alias
  (credentials on stdin, not the role's `mc alias set` arguments), the
  crontab and the Nyxmon check are probed read-only and written only when
  they differ. Fake connector, parity, host script and smoke tests; see
  [echoport](services/echoport.md).

- `ops_deploy.services.logyard`: `deploy_logyard`, `deploy_logyard_core`,
  `deploy_logyard_ingress` and `deploy_logyard_vector`, ports of the
  `logyard_deploy`, `logyard_ingress_deploy` and `logyard_vector_deploy` roles
  and the playbook steps around them (Nyxmon checks upsert). Templates shipped
  unchanged, files byte-identical to the roles'; Grafana is restarted only
  when its datasource, dashboards or network changed. See
  [logyard](services/logyard.md).

- `ops_deploy.infra`: `deploy_docker_install` and `deploy_vector_apt_install`,
  ports of the `docker_install` and `vector_apt_install` roles (the repository
  files are the ones the roles write). See [infra](infra.md).

- `ops_deploy.services.work_app`: `deploy_work_app_backup`,
  `deploy_work_app_restore` and `deploy_work_app_remove`, ports of the
  `work_app_backup`, `work_app_restore` and `work_app_remove` roles. The
  archive layout and `metadata.yml` match the roles', so either tool restores
  the other's archives. Restore checks the archive (slug, metadata, version)
  from its listing before it changes anything. Fake connector and smoke
  tests; see [work_app](services/work_app.md).

- `ops_deploy.services.work_app`: `deploy_work_app`, a port of the
  `work_app_deploy` role (rsync method) and of the port preflight, Echoport
  backup target and Nyxmon health check in ops-control's
  `deploy-work-app.yml`. `.env`, unit and Traefik route are byte-identical to
  the role's (parity tests against the vendored templates). `src/` and
  `ledger/` are synced with `--delete` inside each, the SQLite database,
  `.env`, venv and static files never are. Migrations, `collectstatic` and the
  upserts run only when needed (the upserts probe read-only first), so a
  converged deploy changes nothing. Fake connector tests and
  `tests/smoke/test_work_app_smoke.py`; see [work_app](services/work_app.md).

- `ops_deploy.services.heis`: `deploy_heis`, a port of the `heis_deploy`
  role (rsync method). `.env`, unit, launcher, fish config and the Traefik
  route (TLS rule, canonical redirect) are byte-identical to the role's
  (parity tests against the vendored templates, including production's
  shape). The Wagtail content reconcilers follow the role's switches
  (production: off) and run only when the source, dependencies or schema
  changed; the SQLite database and media are never shipped or deleted. Fake
  connector, parity and smoke tests; see heis (its page was removed with the module).

- `ops_deploy.services.archive`: `deploy_archive`, a port of the
  `archive_deploy` role (rsync method) plus the steps ops-control's
  `deploy-archive.yml` runs around it (MinIO bucket and service account,
  local media migration, Echoport backup target). Ships the role's templates
  unchanged, so env files, units and the Traefik route are byte-identical.
  migrate/collectstatic, the admin account, MinIO and Echoport are probed
  read-only and written only when they differ; credentials travel on stdin
  only. Fake connector, parity and smoke tests; see
  [archive](services/archive.md).

- `ops_deploy.services.chesslab`: `deploy_chesslab`, a port of the
  `chesslab_deploy` role (rsync method) and of the Echoport backup target and
  Nyxmon health check upserts in ops-control's `deploy-chesslab.yml`.
  `.env`, unit and Traefik route are byte-identical to the role's (parity
  tests against the vendored templates). Like the playbook, it checks the app
  port before any change and stops when the SQLite database is missing.
  Migrations, `ensure_admin` and the upserts run only when something needs
  them (the upserts probe read-only first), so a converged deploy changes
  nothing. App users (a JSON list secret) reach the host only on stdin. Fake
  connector tests and `tests/smoke/test_chesslab_smoke.py`; see
  [chesslab](services/chesslab.md).

- `ops_deploy.services.delve`: `deploy_delve` and `build_delved`, a port of
  the `delve_deploy` role (the Delve backend Go binary behind Traefik, plus
  the Discovery collector oneshot and timer). The binary is cross-compiled on
  the controller as the playbook does; reproducible builds keep an unchanged
  checkout a no-op. A new binary is staged next to the old one and renamed
  in, since writing into the running executable fails. Env file, units and
  route are byte-identical to the role's; Traefik picks the route up through
  its file watcher (the role's reload handler is a no-op). Optional
  `public_health_check` checks `/health` through Traefik on the host. Fake
  connector, parity and smoke tests; see [delve](services/delve.md).

- `ops_deploy.services.recorder`: `deploy_recorder`, port of the
  `recorder_deploy` role plus the controller build (`npm ci`, `npm run build`,
  `go build` for linux/`goarch`) and the external-URL smoke gate of
  ops-control's recorder playbook. Env file, unit and Traefik route are
  byte-identical to the role's (parity tests against the vendored
  templates); recorder restarts only when the binary, env file or unit
  changed, and Traefik is never restarted (the role's reload is a no-op).
  Fake connector tests and `tests/smoke/test_recorder_smoke.py`; see
  [recorder](services/recorder.md).

- `ops_deploy.services.static_site`: `deploy_static_site`, port of the
  `static_site_deploy` role. Controller-side source validation (regular files
  only, no symlinks, optional exact file allowlist), rsync publish, hardened
  loopback HTTP server unit and Traefik route; server script, unit and route
  are byte-identical to the role's (parity tests against the vendored
  templates). The service restarts only when the server script or unit
  changed; Traefik is never restarted. Fake connector tests and
  `tests/smoke/test_static_site_smoke.py`; see
  [static_site](services/static_site.md).

- `sync_tree` takes `chmod` (rsync `--perms --chmod=...`): modes are enforced
  on existing files too and a mode-only difference counts as a change. Used
  for the static site's `D0755,F0644` / private `D0750,F0640` publication.

- `ops_deploy.services.marina`: `deploy_marina`, a port of the `marina_deploy`
  role (rsync method, uv). `.env`, `gunicorn.sh`, unit, fish config and Traefik
  route are byte-identical to the role's (parity tests against the vendored
  templates). The source sync never deletes, as in the role, so the database,
  media and collected static files stay. Migrations, `collectstatic` and
  `ensure_superuser` run only when something needs them, so a converged deploy
  changes nothing; the admin account travels on stdin only. Fake connector tests
  and `tests/smoke/test_marina_smoke.py`; its page was removed with the module (see [django_site](services/django_site.md)).

- `ops_deploy.services.opaq_app`: `deploy_opaq_app`, port of the
  `opaq_app_deploy` role together with the steps of `deploy-opaq-app.yml`
  around it (the guard against taking over a name a static page routes, the
  login and allowlist checks, the Echoport backup target and the Nyxmon
  health check) and the playbook's port preflight (nothing but opaq-app
  may listen on the app port). Environment file, unit and Traefik route are byte-identical
  to the role's (parity tests against the vendored templates); the route is
  written without a Traefik restart, as the role does. The database lives
  outside the synced tree and is never touched by a sync. The Echoport and
  Nyxmon entries are probed first and written only when they differ. Fake
  connector tests and `tests/smoke/test_opaq_app_smoke.py`; see
  [opaq_app](services/opaq_app.md).

- `ops_deploy.services.weeknotes_home`: `deploy_weeknotes_home`, a port of the
  `weeknotes_home_deploy` role (rsync method) and of the FastDeploy service
  row, Echoport backup target (with its FastDeploy service token, issued only
  when the stored one is unusable and piped, never written) and Nyxmon check
  upserts in ops-control's `deploy-weeknotes-home.yml`. Env file, unit and
  Traefik route are byte-identical to the role's (parity tests against the
  vendored templates). Like the playbook, it checks the app port before any
  change. Migrations and `collectstatic` run only when needed, and
  `src/daybook.egg-info` is not removed by the sync, so a converged deploy
  changes nothing (the role restarts the service on every run). Fake
  connector tests and `tests/smoke/test_weeknotes_home_smoke.py`; see
  [weeknotes_home](services/weeknotes_home.md).

- `ops_deploy.infra`: `deploy_traefik`, `deploy_traefik_backup`,
  `deploy_traefik_restore` and `deploy_traefik_remove`, ports of the
  `traefik_deploy` (full deploy), `traefik_backup`, `traefik_restore` and
  `traefik_remove` roles. Static config, unit, certificate list and log
  rotation are byte-identical to the role's (parity tests against the
  vendored templates). Deploy, restore and remove refuse transaction-managed
  hosts before any change, as the role's guard does. The static config and
  certificate list are validated before anything is written, a new binary
  must report its version before Traefik restarts, and Traefik restarts only
  on a real change (also a new binary, which the role leaves running old).
  A release checksum is required. Fake connector tests and
  `tests/smoke/test_traefik_smoke.py`; see [Traefik](traefik.md). PyYAML is
  now a runtime dependency (certificate list validation).
- The vendored-template check accepts templates in role subdirectories
  (`<role>__<dir>__<file>`).

- `ops_deploy.infra` (outside the size-capped layer): `deploy_postgres_install`
  and `deploy_redis_install`, ports of the `postgres_install` and
  `redis_install` roles. `pg_hba.conf`, the `conf.d` drop-in, `redis.conf` and
  the PGDG `.sources` file are byte-identical to what the roles write (parity
  tests against the vendored templates and macmini's files). Databases go
  through `postgres_database`, which never drops or recreates; `redis.conf`
  (it may hold `requirepass`) is written with `secret_file` and the old file
  kept as a backup like the role's; a server that answers without its
  password or started before its current `redis.conf` is restarted. Fake
  connector tests and `tests/smoke/test_infra_smoke.py`; see
  [PostgreSQL and Redis](infra.md).
- `postgres_database`: while the server is not installed or not running at
  planning time (the same deploy sets it up) the plan treats the role and
  database as new instead of failing; new `port` (cluster) and `enabled`
  arguments; psql now always passes `-p`.

- Base deploys in `ops_deploy.base` (outside the size-capped layer), ported
  from the ops-library base roles: `hostname`, `headless_mode`,
  `systemd_unit_masks`, `ssh_authorized_keys` (whole file, byte-identical to
  the role's template, installed atomically), `uv_install` and
  `shell_basics` (pinned, checksum-verified downloads renamed into place),
  `nodejs_install` (NodeSource line, apt pin, read-only version check).
  Fake connector tests for each and `tests/smoke/test_base_smoke.py` (two
  runs per deploy, the second without change); see [base deploys](base.md).

- Size cap: `just size-cap` (`scripts/size_cap.py`, also a CI step and a
  test) fails when helpers + ops + core exceed 1,500 code lines; see
  [development](development.md#size-cap-on-the-shared-layer).
- `BaseServiceConfig` no longer imports pydantic's private
  `ModelMetaclass`; `Config(...)` and the `model_validate*` methods still
  raise `ConfigValidationError`. Constructor calls on config classes are
  now type-checked against the field types (previously typed `Any`), so
  pass `SecretRef(...)` rather than a plain string in typed code.
- `systemd_unit` drops its unused `unit_dir` argument.

- `fastdeploy` service: port of the `fastdeploy_deploy` role (rsync method)
  with `FastdeployConfig`, byte-identical env, unit and sudoers files (parity
  tests against the vendored role templates), host-state
  `persistent_excludes` (registered services, env files, venv, build output),
  NodeSource Node.js, a frontend build gated on a digest of its inputs, change
  -gated `uv sync`/`syncservices`, initial and legacy token users created only
  when missing, the role's unconditional restart and a token-minting auth
  check; fake connector scenarios and a smoke test (`FASTDEPLOY_SOURCE`).
- `postgres_database` helper: login role, database and schema owner; the
  password goes to PostgreSQL as a SCRAM verifier computed on the controller.
- `sudoers_file` helper: sudoers drop-in validated with `visudo` before it
  replaces the installed rule.
- `secret_stdin` operation: run a command with a secret on stdin.
- Smoke VM: PostgreSQL 17 from PGDG and `build-essential` (asyncpg has no
  wheel for Python 3.14 on arm64).

- `sync_tree` compares files by checksum and no longer syncs times
  (`-rl --checksum` instead of `-rlt`): a fresh clone of unchanged code is a
  no-op. Real-rsync test for time-only differences; the nyxmon smoke deploys
  from a fresh export and expects no mutating change.
- `nyxmon` service: port of the `nyxmon_deploy` role (rsync method) with
  `NyxmonConfig`, byte-identical env and unit files (parity tests against the
  vendored role templates), host-state `persistent_excludes`, SQLite privacy
  (umask drop-ins, `0600` database), an OpsGate live-environment check, fake
  connector scenarios and a smoke test (`NYXMON_SOURCE`).
- Deploy helpers in `ops_deploy.helpers`: `system_user`, `systemd_unit`,
  `service_rollout` (daemon-reload and restart only on change; optional
  unconditional restart), `uv_sync` and `django_manage` (run as the service
  user via `runuser`, gated with `when_changed`), `traefik_route` with
  `TraefikRoute`/`BasicAuth` (controller-side bcrypt in `htpasswd -B` format,
  reusing a deployed hash that still matches), and the read-only checks
  `wait_port` and `http_check`.
- Test harness: `OpResult.read_only` and `FakeRun.mutating_changed_ops`, so a
  converged second run can be asserted while ignoring read-only checks.
- `system_user` leaves an existing user's home, shell and primary group
  unchanged, as the roles do, and logs a warning on any difference.
- `toyweb` service: a toy uv/Django app that uses every helper plus
  `sync_tree` and `secret_file`, with deploy-level scenarios.
- Parity tests against the nyxmon and fastdeploy Traefik role templates.
- New dependency `bcrypt`; new dev dependencies `pyyaml`, `types-pyyaml`.

## 0.1.0 (unreleased)

- Project skeleton: uv, ruff, mypy (strict), pytest, mkdocs, GitHub Actions CI.
  pyinfra pinned to `3.10.*`, Python 3.12+.
- `BaseServiceConfig` with `CHANGEME` rejection (input, defaults and
  validated values), sanitized `ConfigValidationError`, `ServiceName` and `UnixUser`
  field types, and `required_secret_keys`.
- `SecretRef`, `SecretValues` (redacted, unpicklable) and the `SecretStore`
  protocol.
- `ops_deploy.testing`: `run_deploy_fake` with recording of facts, shell
  commands, uploads and `FunctionCommand` callbacks; `RecordingRsyncRunner`.
- Injectable controller-side rsync runner (`ops_deploy.core.rsync`).
- `toy` service deploy with first-run, no-op and change-run tests.
- `ops_deploy.ops.sync_tree`: rsync a controller directory to the host,
  replacing `ansible.posix.synchronize`. Plan-time itemized dry run (cached, so
  it runs once per deploy), owner set with `--chown` and never preserved,
  mandatory excludes for VCS/tool state and deploy state markers. The toy
  service uses it.
- `ops_deploy.ops.secret_file` and `SecretContent`: install a secret sent over
  stdin with a host-side Python installer that never follows symlinks and
  works through descriptors: a private 0700 staging directory next to the
  destination (checked on its descriptor), a 0600 `O_EXCL` file inside it,
  `fchown`/`fchmod`/`fsync`, and a rename as the commit point (directory
  `fsync` and staging cleanup after it are best effort). Interrupted or failed
  writes leave the destination untouched and remove the staging directory;
  leftovers from a killed run are removed by the next run. Forces
  `_get_pty=False`. Hosts need `python3` 3.8+.
- Harness: `FakeRun.stdin` records command stdin (excluded from `all_text()`),
  and `OpResult.args` records pyinfra's operation argument strings (included
  in `all_text()`).
- Smoke target: `smoke/vm.sh` and `just smoke-up`/`smoke`/`smoke-ssh`/`smoke-down`
  manage a local lima Ubuntu 24.04 VM with root SSH (pinned host key), uv and
  Traefik. `just smoke` deploys toyweb twice over pyinfra's ssh connector
  (second run: no mutating changes) and runs `secret_file` fault and leak
  tests on the VM.
- `ops_deploy.testing.run_deploy_ssh` and `SshRun`; `DeployRun` is the shared
  base of `FakeRun` and `SshRun` (`succeeded`, `changed_ops`,
  `mutating_changed_ops`, `op`).
- `sync_tree` passes `--omit-dir-times`: an app writing into a synced
  directory no longer makes every later deploy resync and restart. It also
  passes `ssh_key`, `ssh_known_hosts_file` and `ssh_strict_host_key_checking`
  from host data to rsync's ssh.

### ZFS storage and scheduled backup APIs

- Add typed pool/dataset bundles with native desired-key validation before key
  publication, original property/boot lifecycle policy and ordered dependencies.
- Add explicit local/USB/archive/mail replication configuration APIs using the
  original policy programs, RAM-only private-file equality and fresh peer keyscan.
- Add the original delegated mail/MinIO source and restore-access preparation;
  configuration deploys do not explicitly execute backups or storage maintenance.
  Preserve equivalent reordered forced-key options and unrelated comments while
  repairing quoted/escaped policy drift with OpenSSH identity boundaries.
- Qualification is in progress; owned file-vdev/component evidence does not attest
  production storage, physical USB/spindown or complete lifecycle parity.

- Home Assistant Assist selection now reads enabled live registry entries for
  automatic STT/TTS discovery and bounded standalone STT readiness. Saved entity
  registries can lag live state; explicit engine settings retain precedence.
  Read-only projections and credentials remain in protected process memory.
