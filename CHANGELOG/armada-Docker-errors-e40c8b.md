# Changelog: Docker errors

- Armada session: `Docker errors`
- Branch: `armada/Docker-errors-e40c8b`
- Base branch: `master`
- Started: 2026-11-26 09:36 UTC

Entries are appended newest last, each stamped with the UTC date and time.

## 2026-11-26 04:02 CST
backup-docker now rides out network and DNS outages instead of restarting, and still restarts when something stays wrong.
- **What Graylog showed:** about 5,000 restarts of the ten dropbox-backup containers in 30 days, up to about 2,000 on one host. About 97% were the Dropbox token refresh failing because DNS or the network was down (*Failed to resolve 'api.dropboxapi.com'*, *Network is unreachable*). The rest were Dropbox 500/503s, timeouts and connection resets. They came in bursts: each restart crashed again within seconds, e.g. about 2,700 restarts during one 10-hour outage on 2026-11-23. The hosts run 2025 builds whose loop let any error end the process.
- **Master before this change** survived failures mid-run, but still crashed at startup while the network or DNS was down, e.g. after a reboot. A Dropbox 5xx at startup exited as "Dropbox refused the saved settings". It also never restarted, however long its passes failed.
- **Now:** each pass reaches Dropbox first, at startup too. A failed pass logs one line, with a traceback only for errors that aren't outages, and the next pass tries again. After an hour of failed passes, `main.py` exits, so Docker or systemd restarts it and the restart shows the trouble. The check also lets a backup pass with nothing to upload notice an outage, which it never did. Settings Dropbox refuses (`AuthError`, `BadInputError`) still stop it at once, now also mid-run. `--once` still fails straight away.
- **Testing:** unit tests for each path, each checked to fail with its behavior removed. In Docker with no network, the new image ran 40 s with 0 restarts while the deployed-era image restarted 9 times. With the limit cut to 8 s it exited and was restarted once, and fake credentials stopped it at once with the setup hint.

## 2026-11-28 11:50 CST
A full Dropbox, or uploads Dropbox refuses, now fail the backup pass. They end in a restart instead of going unnoticed. This fixes a finding from the PR #4 review.
- **Before:** every per-file upload error was logged, and the pass still counted as done. With Dropbox full, or a token missing the write permission, the failure clock never started and nothing restarted.
- **Now, Dropbox full (`insufficient_space`):** the other files still try, since smaller ones may fit. The pass then fails after saving the checksums of what did upload, and `main.py` retries it and restarts after an hour.
- **Now, refused credentials (`AuthError`):** the pass stops at once, and `main.py` exits with the setup hint.
- **Unchanged:** other per-file errors, e.g. a name Dropbox won't save such as `desktop.ini`, still only skip that file, because a restart wouldn't fix them.
- **Testing and docs:** tests cover each case, and each fails with its behavior removed. The README's `insufficient_space` row says what now happens.

## 2026-11-28 11:53 CST
`./setup.py service` now says when the service's first pass failed, instead of only "is running". This fixes a finding from the PR #4 review.
- **Before:** if Dropbox couldn't be reached when the service was installed, e.g. the network wasn't up yet, the error line in the log excerpt was easy to miss under "is running".
- **Now:** it says the first pass failed and the service keeps trying.
- **Refusals:** setup also counts a "refused the saved settings" line as "didn't start" even while systemd still says active. The next change logs that refusal just before exiting, so setup can read it before systemd notices.
- **Testing and docs:** tests cover both, and each fails with its behavior removed. The README's description of step 4 matches.

## 2026-11-28 11:55 CST
`main.py` now logs why it exits, and logs any error Dropbox reports in one line. This fixes findings from the PR #4 review.
- **Exit reasons:** "refused the saved settings" and "passes have failed for 60 minutes" used to go only to stderr, through `sys.exit`, so a `LOG_FILE` never said why it stopped. They're now logged like everything else, still with exit code 1. A real run with fake credentials showed the refusal once in the output and once in `LOG_FILE`.
- **One line for Dropbox's errors:** a pass that fails with an error Dropbox reported (`DropboxException`) is logged in one line, like a network error. That covers a 5xx, a full Dropbox, and a rate limit on the token refresh, which the SDK doesn't retry. Only other errors, which may be bugs, get a traceback.
- **Not changed:** a 401 whose content type isn't exactly `application/json` would still trip an assert in the SDK and wait out the hour. Dropbox's own 401s carry exactly `application/json`, as a request with a fake token showed, so only something between this machine and Dropbox could send one. The project's style is not to code for that.
- **Tests:** these gaps from the review are now covered:
  - a 5xx and a rate limit are logged without a traceback;
  - the account check uses your own root;
  - a restore pass that is refused, or keeps failing, stops the same way as a backup pass;
  - the older loop test raises a real network error.

  Each new check fails with its behavior removed.

## 2026-11-28 11:57 CST
Added a test that keeps setup's reading of the service log in step with `main.py`. Setup tells a refusal from a failed first pass by `main.py`'s wording, so rewording either message now fails this test instead of quietly turning off setup's detection.
