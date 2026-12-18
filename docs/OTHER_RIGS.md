# Other rigs

Checks of whether the UORED method carries over to three other public bearing data sets. Moved out
of the [README](../README.md), whose headline result they qualify: the method transferred poorly.
"Poorly" means two different things here. On Paderborn it missed most damage. On the two
run-to-failure data sets, NASA/IMS and Ferrara, every failing bearing was in alarm at the end, and
the problem was false alarms before the damage.

The UORED fusion model cannot run on other rigs (no microphone, different sensors and sample
rates), so these checks reuse the *method*: the same vibration features, healthy-only models and
3-of-5 alert rule. Nothing was tuned on their outcomes.

**Paderborn KAt (32 bearings, 64 kHz, six folds each holding out one healthy bearing).** The
method does not transfer across bearings. Window balanced accuracy was 0.54-0.59 (0.5 is chance).
At the recording level the healthy reference never alarmed on a healthy recording but caught only
20% of damaged ones; Isolation Forest caught 32% while alarming on 17% of healthy recordings, all
from one bearing (K002). Calibrating on that bearing's own healthy measurements removed those
false alarms but cut its fold's recall from 0.88 to 0 for artificial damage and 0.75 to 0.38 for
real damage.

A follow-up added after that result (`vibration_relative`: crest factor, kurtosis and each band's
share of 0-10 kHz energy, so sensor gain cancels) did worse: balanced accuracy 0.49-0.53 and
10-17% of damaged recordings caught. Sensor gain was not the reason for the poor transfer; a model
fitted on other bearings does not carry over with these features. See
`reports/paderborn-evaluation/`.

`notebooks/paderborn_kaggle.ipynb` runs this same evaluation on Kaggle for a machine without the
disk or bandwidth for it: it clones the repository, calls `fabguard.paderborn.run` with
`source="zenodo"` (the command-line default is `official`), shows the three summary tables and
zips the output for download into `reports/paderborn-evaluation/`. It is the only notebook, it
covers Paderborn alone and it has no saved outputs, so nothing in the repository records whether
the committed Paderborn results came from the notebook or from the command. The IMS and Ferrara
results come from `fabguard-ims` and `fabguard-ferrara`. To rerun Paderborn locally:
`uv run fabguard-paderborn` (add `--source zenodo` for the mirror), which downloads about 5.4 GB one
bearing at a time and rewrites `reports/paderborn-evaluation/`.

**NASA/IMS run-to-failure (3 tests, 4 bearings each, 20 kHz snapshots every 10 minutes).** The
archive is the 1,075,597,174-byte file that `fabguard.ims.URL` served on 2026-10-15; its SHA-256 is
pinned in `ims.py` and checked before anything is unpacked. On 2026-12-17 that URL answered 403
(`AccessDenied`) to an anonymous request, so a fresh download may fail; a copy placed at
`data/ims/bearings.zip` is checked against the same digest. Each
bearing got its own model fitted on its own early snapshots, as if commissioning a new machine.
Three commissioning rules were compared; the last two were added after the first was seen to fail.
Figures are for the healthy reference, counted over recorded time, on the other bearings before a
failing bearing on the same shaft entered its final alarm (after that they see its vibration):

| Commissioning rule | False alarms/day | Time in alarm | Failing bearings in alarm at the end |
|---|---|---|---|
| first 24 h | 1.78 | 21% | 4/4 |
| first 72 h | 0.10 | 0.6% | 4/4: last 75 h (test 2), 59 h (test 3), 50 h and 158 h (test 1) |
| first 24 h, re-fit after any stop of 12 h or more | 1.69 | 22% | 4/4 |

Isolation Forest was worse on false alarms in every rule (0.91/day with 72 h). The 24-hour rule
failed on test 3, where the machine's normal level drifted after the first day, and on test 1,
where the rig stopped for days. Re-fitting after a stop only helped test 1, and re-fitting can
also learn damage that is already present as normal. The 72-hour rule worked best but was picked
after seeing these tests, uses 44% of test 2's short life as baseline, and still left unattributed
alarm episodes on test 1's failing bearings, so it needs a check on data it has not seen. See
`reports/ims-evaluation/`.

**University of Ferrara run-to-failure trials (the independent check of the 72-hour rule).** Three
continuous trials of 165-410 h, one record every 5 minutes, one test bearing each and no healthy
companion. The [protocol](../reports/ferrara-evaluation/PROTOCOL.md), including when damage starts
(trailing one-hour RMS held at twice its first-day level) and what would confirm the rule, was
written before the data was opened. **The rule was not confirmed.** With the healthy reference,
every bearing was in alarm at the end, but before damage started:

| Trial | Time in alarm, 24 h baseline | Time in alarm, 72 h baseline | 72 h alarm episodes |
|---|---:|---:|---:|
| E1 (410 h) | 84% | 24% | 142 |
| E2 (165 h) | 92% | 1% | 1 |
| E3 (199 h) | 82% | 92% | 3 (one long alarm) |

The longer baseline helped where the change it absorbed was run-in, as on IMS (E2's level rose
for three days, then held). It did not help where the level kept creeping (E3's RMS climbed to
65% above its first-day level by hour 168, still below the damage line) or flickered (E1). Whether E3's early
alarm was a correct early warning cannot be told from this data; the protocol counts it as false.
The pre-registered episodes-per-day metric also hid continuous alarms, so time in alarm is shown.
A rerun on Google Colab (Linux x86_64) from a fresh download reproduced `per_trial.csv` and
`summary.json` byte for byte; anomaly scores differed by at most 7×10⁻¹³ and every alarm matched
([details](../reports/ferrara-evaluation/REPRODUCTION.md)).
See `reports/ferrara-evaluation/`.
