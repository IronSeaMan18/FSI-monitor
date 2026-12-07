# FSI Monitor — Bug Tracker

## Fixed in v3.8.0
| ID | Sev | Description | Root cause | Fix |
|---|---|---|---|---|
| B-020 | HIGH | **False/duplicate vessels** | Bilbao names carry trailing `*` (provisional) + padding -> 2nd DB key for same ship | `clean_name()` strips markers; `norm_key()` dedupes; earliest ETA kept |
| B-021 | HIGH | "string did not match the expected pattern" | Bilbao ETAs are Spanish (`5 Ago`) -> JS `new Date()` Invalid Date | `parse_eta()` with ES+EN month maps -> ISO |
| B-001 | CRIT | `/api/shipnext` 33 s, returns empty flags | `resolve_flag()` did full DB read per IMO; VF blocked | in-memory cache + background resolver |
| B-002 | CRIT | Lost flag writes / corrupt JSON risk | 25 threads read-modify-write same file, no lock | `RLock` + atomic `tmp`+`os.replace` |
| B-003 | MED | UI shows "Runs: 0 / Last: never" | `/api/shipnext` never bumped `meta.runs` | shared `_fetch_endpoint()` calls `bump_run()` |
| B-004 | MED | KeyError on DB without `meta` | direct `db["meta"]["runs"]` | `setdefault` guards |
| B-005 | MED | Flag cache lost every restart | gitignored DB on ephemeral disk | committed `flags.json` seed (82 IMOs) |
| B-006 | MED | Cannot diagnose failures | bare `except:` in 8 places | typed `except Exception as e` + `log()` |
| B-007 | LOW | Dead IMOs retried every refresh | no negative cache | 24 h TTL negative cache |
| B-008 | HIGH | **Changed ETA never updated** | `merge_into_db` only filled empty fields | volatile fields always refresh |
| B-009 | MED | ETA sort wrong across sources | display strings sorted as text | `etaISO` field, sort on it |
| B-010 | LOW | Stale past arrivals shown as current | no ETA expiry | `hidePast` filter (default ON, toggleable) |
| B-011 | LOW | Port selection wiped each release | localStorage key bump | `lsMig()` migrates fsi12->fsi13 |
| B-012 | LOW | Errors scrolled away unseen | 3-line log only | persistent red error panel |
| B-013 | LOW | 12 ports fetched serially | sequential await loop | concurrency-4 parallel pool |
| B-014 | LOW | Cold start every visit | Render sleeps at 15 min | `/api/ping` keep-alive every 10 min |
| B-015 | LOW | Dead type filters | Catalan leftovers from Barcelona | removed |
| B-016 | MED | Anyone could poison flag cache | `CORS *` on `/api/saveflag` | CORS removed on write endpoint |
| B-017 | MED | Arbitrary strings written as flags | no validation | `^[A-Z]{2}$` + `^\d{7}$` IMO |
| B-018 | LOW | Silent breakage if ShipNext rotates IDs | no monitoring | `/api/health` probes all 9 ports |

## Open / known limitations
| ID | Description | Mitigation |
|---|---|---|
| B-100 | VesselFinder blocks Render IP | `flags.json` seed + background top-up; non-fatal |
| B-103 | Bilbao publishes no IMO -> name keys | flags come inline from PA, so acceptable |
| B-104 | Render free tier: DB resets on redeploy | flags.json survives; vessel history does not |
| B-105 | Latent: `/api/port` (VesselFinder listing) still exists and is still the frontend's `else` fallback in `fetchAll()`. No currently configured port reaches it — all 12 have `direct:` or `sn:` — but adding a port with neither would silently reintroduce the ~60 s hang removed in v3.10.2 (B-023/B-024). | Documented only; no code change. If you add a port, give it `direct:` or `sn:`, never rely on the VF fallback. |

### Closed limitations (were listed as open, superseded by later work)
| ID | Description | Closed by | Resolution |
|---|---|---|---|
| B-101 | Vilagarcía absent from ShipNext (was VF-only, "needs alternate source") | **v3.9.0** | Direct PA feed found: `portovilagarcia.es/MDB_BARCOS.php` — 15 fields incl. name, flag, ETA, agent. No VF dependency. 14 vessels, 100% flagged. |
| B-102 | ShipNext under-covers Ferrol; mitigation read "VF supplement configured" | **v3.10.2** | The VF supplement was **removed, not configured** — it hung ~60s against Render every call (VF IP-blocked since v3.5.1) and contributed zero data while starving the fetch pool. See B-023/B-024. Ferrol is ShipNext-only by design now. **Do not re-add a VF supplement.** A real PA source would need Ferrol PA login credentials (`comercial@apfsc.es`), never obtained. |

## v3.10.1
| ID | Sev | Description | Root cause | Fix |
|---|---|---|---|---|
| B-022 | **HIGH** | **ETA time wrong on every Avilés & Vilagarcía record** — all showed 00:00 | `parse_eta` regex `^(\d{1,2})/(\d{1,2})(?:[ T]+...)` handled `DD/MM HH:MM` but not `DD/MM/YYYY HH:MM`. The `/2026` blocked the optional time group, so hh/mi defaulted to 0. Found by user cross-checking NQ TULIPA (CSV `03/08/2026 22:00` vs dashboard `03 Aug 00:00`). | Regex now `^(\d{1,2})/(\d{1,2})(?:/(\d{2,4}))?(?:[ T]+(\d{1,2}):(\d{2}))?`; explicit year trusted (2-digit -> +2000), rollover inference only when absent. 9/9 format regression suite. |

## v3.10.2
| ID | Sev | Description | Root cause | Fix |
|---|---|---|---|---|
| B-023 | **HIGH** | Persistent red error banner "Ferrol (VF+): AbortError \| San Ciprián (VF+): AbortError" on every load | Live-tested against Render 3x: `/api/port` (VesselFinder) hangs **~60.6s every single time**, consistent to the tenth of a second — VF never responds; something (likely Render's own platform proxy timeout) eventually kills the connection at ~60s. Browser's own `AbortSignal.timeout(45000)` always loses that race first. VF confirmed permanently unreachable from Render (documented since v3.5.1). | Removed `vfsupp:true` from San Ciprián/Ferrol; deleted the VF+ job push entirely. Both ports were already fully covered by ShipNext (4 and 5 vessels respectively, verified stable across repeated live calls) — the VF+ job was contributing zero data and only cost time. |
| B-024 | MED | "Different quantity of vessels each reload" | Direct consequence of B-023: the two doomed VF+ jobs occupied 2 of the 4 parallel worker slots for the full 45s before aborting, starving/delaying the queue behind them. Total load time stretched to 45-60s+; anyone viewing the dashboard before that tail completed saw whichever partial subset had loaded so far — different every time depending on timing. | Same fix as B-023. Verified: two full back-to-back runs of all 12 real sources against the live deployment returned **identical results, port-by-port** (179/179 total, e.g. Bilbao 50/50, Vigo 23/23, Marín 8/8) — confirming the underlying data sources were never the source of the nondeterminism. |

## v3.10.3
| ID | Sev | Description | Root cause | Fix |
|---|---|---|---|---|
| B-025 | **HIGH** | ShipNext-only vessels showing blank/white flag (e.g. GCL PRAIA MOLE, GENCO FREEDOM, MALYOVITSA, KENNADI at Gijón/Avilés) | Two compounding causes: (1) `flags.json` seed hadn't been refreshed since **27 Jul** — 6+ weeks stale, so none of the currently-planned Sep/Oct vessels were in it. (2) Genuine code bug: `queue_flags()` used a permanent `set()` to track queued IMOs, so any IMO that failed VF resolution once (guaranteed, since VF blocks Render) was excluded from ever being retried again for the life of the server process — silently defeating the 24h negative-cache TTL that was supposed to allow retries. | (1) Ran `refresh_flags.py` — resolved 74/74 new IMOs, seed grew 145 -> 219, tracked-flag total 53. (2) Replaced `_resolve_seen` set with a `{imo: last_queued_ts}` dict; an IMO is only skipped if it was queued within the last `NEG_TTL` (24h), restoring real retry capability. |

## v3.12.1
| ID | Sev | Description | Root cause | Fix |
|---|---|---|---|---|
| B-106 | **HIGH** | Dashboard shows 0 vessels and never fetches — "showing 0 vessels at all, no searching". Only clue is `PORTS (0)`. | Picker's **None** button (and region toggles) can leave zero ports selected; that is persisted to `localStorage` and restored on reload because `lsMig()` treats `"[]"` as a valid value. `fetchAll()` then builds zero jobs and returns silently; `render()` says "No vessels match.", which reads as a data problem. Pre-existing since the picker was added; surfaced the day after v3.12.0. | Heal at page load only (restore all 12 + log it); `fetchAll()` with zero ports logs an explicit message, clears loading state, rebuilds the table and returns; empty table explains itself. 12/12 headless tests incl. mid-session None (no auto-restore) and recovery. |

## v3.12.2
| ID | Sev | Description | Root cause | Fix |
|---|---|---|---|---|
| B-107 | **HIGH** | Every Spanish-flagged vessel at Avilés shows a blank flag; `flagName` renders as `Espa�A`; accented vessel names corrupt | Avilés CSV is served as cp1252 (`ESPA\xd1A`) but `_pa_rows()` decoded it as UTF-8 with `errors="replace"`, turning Ñ into U+FFFD so `es_flag()` never matched. Since v3.9.0; hidden until All flags exposed ES rows. | Strict UTF-8 with cp1252 fallback. Live-verified: 3/3 Spanish rows -> `ES`, 0 U+FFFD. |
| B-108 | MED | Resolved non-tracked flags (PA, CY, AG…) show 🏳️ — indistinguishable from an unresolved flag | `flagEmoji()` only mapped the four tracked flags. | Derive emoji from the ISO code; 🏳️ only for empty/invalid. |
| (B-025) | — | 39 of 77 planned IMOs missing from `flags.json` after 4 days; 12 of them on tracked flags and therefore absent from the default view | Seed staleness — ShipNext horizon rolls faster than manual refreshes | `refresh_flags.py` run, 39/39 resolved, seed 219 -> 258. Durable fix (scheduled GitHub Action) still open. |

## v3.13.0
| ID | Sev | Description | Root cause | Fix |
|---|---|---|---|---|
| B-109 | **HIGH** | Managers saved through the dashboard's **Save manager** form vanish on the next deploy | `save_managers()` writes to `managers.json` on Render's ephemeral disk (same class as B-104). Every push — including the daily seed refresh — wipes it. Shipped in v3.12.0 without noticing. | Daily workflow pulls `/api/managers` from the live server and merges it into the committed `managers.json` **before** pushing. `save_manager()` also preserves fields it doesn't own (`phone`, `notes`). |
| (B-025) | — | Seed decayed 94% -> 50% in four days; manual refresh cannot keep pace | ShipNext horizon rolls faster than any manual cadence | `.github/workflows/refresh-seeds.yml` daily at 05:00 UTC. First run must confirm VesselFinder accepts GitHub's IPs. |

## v3.15.0
| ID | Sev | Description | Root cause | Fix |
|---|---|---|---|---|
| B-110 | **CRIT** | "Broken completely": manager directory gone, flags halved | 23 Oct web upload of an older chat package overwrote fsi_monitor.py v3.14.0 and flags.json (two development lines, no merge) | v3.14.0 restored from cb3876f; chat fixes ported on top; flags unioned (816). Rule added to HANDOFF §9: always start from the repo HEAD |
| B-026 | **HIGH** | Avilés vessels blank flag although feed says "Is. Marshall" (ASL ARK, MYRTO) | exact-string lookup; source uses abbreviation | `_fold()` normalisation; unmapped names logged |
| B-029 | **HIGH** | ALICANTE shown MT (really MH); WILSON GOOLE BB (really BS) | Bilbao PA publishes stale flags | names.json cross-check vs AIS; "⚠ port: XX"; filter matches either |
| B-030 | HIGH | Vilagarcía HTTP 503 | feed host moved to portovilagarcia.es | URL updated |
| B-031 | MED | Gijón PCS feed could never produce data | Posidonia is a JS app | feature removed |
| B-111 | LOW | tests/test_ports_b106.js 2 failures from mid-Oct | fixed September fixture ETAs hidden by Hide-past | fixtures relative to today |

## v3.16.1
| ID | Sev | Description | Root cause | Fix |
|---|---|---|---|---|
| B-112 | MED | PSC badges take ~2 min to appear and trickle in | throttle end-to-start (~3 s/vessel); one request per vessel; cache wiped by daily redeploy with no warm-up | start-to-start throttle; batch endpoint + background worker; warm on list fetch, at boot and every 6 h |
| B-113 | HIGH | Combined Inspection Request button appears dead | v3.16.1 awaited PSC status (up to 20 s) before opening; errors in async onclick were silent | open immediately, refresh in place when PSC arrives; try/catch → alert |
| B-114 | HIGH | Bilbao: port names in ETA column, wrong GT, past arrivals listed | port page gained extra tables (arrivals/departures/at berth); parser used fixed column positions on every flagged row | parse only 'Expected arrival' table, header-driven columns, drop non-date ETA, exact GT header |
| B-115 | MEDIUM | Avilés: reflagged ship shown with old flag (WILSON GRIP MT, AIS BS) | Avilés flag taken from PA CSV only and saved over AIS; PA record stale after reflag | AIS seed wins, conflict shown '⚠ port: XX'; daily job re-checks all Avilés IMOs |

