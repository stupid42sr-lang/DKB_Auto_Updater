Public distribution repository for DKB only.
Project sources live in the Private DKB_Auto repository.
Initial Full contains versioned sibling project/Base/Runtime/engine4/updater folders.
Subsequent releases contain changed-file deltas, manifests and SHA256SUMS.txt.
Real user credentials/settings are never bundled; Full provides an empty license.dat.

update.cmd --install C:\Vampire\DKB_Auto --github --check
update.cmd --install C:\Vampire\DKB_Auto --github
update.cmd --install C:\Vampire\DKB_Auto --zip <delta.zip> --sha256 <hash>
update.cmd --install C:\Vampire\DKB_Auto --repair
update.cmd --install C:\Vampire\DKB_Auto --recover
update.cmd --install C:\Vampire\DKB_Auto --finish

Keep the app closed while updating. The existing project mutex is checked.
The updater compares the installed bytes with the latest release manifest and replaces every
different or missing managed file, whatever version or state the installation is in.
Files come from the delta, a published Full, the installer-stable payload, then older deltas.
Every file must match the SHA256 of the authenticated release manifest.
Leftover lock/stage/backup/journal files never block an update; named mutexes show a live one.
An interrupted replacement is finished at the next program start or by the next update.
--repair (DKB_업데이트_복구.bat) also returns files held by an interrupted older updater.
Failures are recorded in .update\logs\DKB-update.log and included in program log uploads.
User license/settings/logs remain untouched. Program files are not kept for rollback.
New STABLE clients ignore prereleases, even if an old config still says allow_prerelease=true.
Both channels use stupid42sr-lang/DKB_Auto_Updater. DEV creates no Release/Pre-release.
DEV reads DEV_index.json directly on the existing STABLE tag configured by dev_anchor_tag.
Only DEV_ assets are added. Existing STABLE assets/names/hashes are never changed or deleted.
Legacy clients still see the same Release tags and fixed STABLE asset names; they ignore DEV_ assets.
DEV requires an installation-local settings/update-channel.json with contract=dkb-update-channel-v1
and channel=DEV. Missing/invalid settings default to STABLE. No device ID/allowlist is needed.
The legacy dev-devices.json is ignored. License/Manager device identity is unchanged.
For bundled installations, managed component changes use the same SHA256 flow.
Skipped releases download only the needed files from the published payload, never a whole Full.
Packaged updater runs from temporary embedded Python so installed DLLs can be replaced.
