# TapoSync for Windows

TapoSync records compatible RTSP cameras, imports remote SD clips and exported video, and can back up selected clips to Google Drive or MEGA. This Windows x64 pilot runs locally. Both example camera profiles start disabled.

## Clone and install on a Windows server

Use the Windows account that will run the recorder. Install Git for Windows, 64-bit Python 3.12 with its Windows launcher, and Node.js 22 with npm. Open a new, regular PowerShell window. Copy the HTTPS clone URL from the repository’s **Code** menu. If the repository is private, use an account with access and complete the GitHub sign-in prompt. Keep tokens out of URLs.

```powershell
Set-Location $HOME
$repo = Read-Host 'Paste the HTTPS clone URL'
git clone $repo TapoSync_Server
Set-Location .\TapoSync_Server
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\tools\package.ps1 -Install
```

The build needs internet access. It creates a virtual environment, installs the locked dependencies, checks the rclone download, builds the dashboard, runs tests and packages the Windows app. On success it installs the unsigned application in `%LOCALAPPDATA%\Programs\TapoSync` and creates the **TapoSync** desktop shortcut. Open that shortcut. No camera, cloud account, firewall change or scheduled task is configured by the build.

To build a portable ZIP instead, omit `-Install`. Extract the entire **TapoSync-Windows-x64.zip** and keep the app folder intact. The portable app uses the same per-user data folder on this computer.

## First launch

1. Start **TapoSync.exe** from the desktop shortcut or the extracted folder. The tray app opens the dashboard in your browser.
2. In the window opened by the app, choose **Create your login**. Enter an email and a unique master password of 15–256 characters. Confirm the password. This signs you in on the recorder. Save your credentials in a password manager. The email is a local username. There is no email verification or reset service. If you refreshed the setup page, choose **Open dashboard** from the tray to get a new setup link. Use the same login every time you return after a lock or restart.
3. In **Storage**, select an empty folder on the recording volume, for example D:\Recordings. Do this before capturing. Adjust the storage budget and free-space reserve for this volume. This app does not repartition disks. It checks the .taposync marker when a disk returns. Keep that file with the archive.
4. In the Tapo mobile app create a dedicated camera account under the camera’s Advanced Settings. Find the camera’s local IPv4 address. Use **Camera 1 → Set up**, enter this address and the separate camera username and password, enable recording, and save. Use the main stream and audio. The recorder expects a private IPv4 address on RTSP port 554. If the stream fails check privacy mode, network isolation and simultaneous stream limits. [TP-Link RTSP help](https://www.tp-link.com/us/support/faq/2680/)
5. Allow about one segment plus processing time. Under **Recordings**, play two clips and check audio, timestamps and continuity. The camera card shows a thumbnail of the last completed clip. New C210 clips use the first frame at or after five seconds, or the last frame for shorter footage. Other models use the opening frame. If your browser struggles to decode the original, use **Compatibility playback** to prepare a temporary preview of a clip up to 128 MiB. The original and downloaded MP4 are unchanged. Pin important evidence before rotation. The official camera app remains independent.
6. In **Cloud backup**, choose a default destination, connect each account under **Manage account**, assign each camera and save settings. For Google authorize in the Windows browser while signed in interactively. For MEGA use a compatible account with email and password. This build has no MEGA two-factor challenge flow. Do not disable account protections. Confirm a new clip is in the TapoSync folder and test restoring a copy from another device. Encrypted copies need your recovery kit. Then decide whether to enable **Automatic cloud cleanup**. It permanently deletes eligible cloud objects, including copies still on the recorder. Unlinking forgets credentials and tracking, leaving previous remote objects in place.
7. Stop the tray app, reopen the same shortcut, and sign in again. Your saved email, password hash, camera settings and storage configuration should persist. Use this verification before enabling startup.

### Login and configuration after a restart

A restart signs out all browsers. If **Create your login** reappears, stop before enrolling again. Check the Windows account and use the tray menu **Open data folder**. The expected database is `%LOCALAPPDATA%\TapoSync\catalog.sqlite`. A different Windows account, a different machine or a custom `--home` folder selects a separate profile. Keep the same Windows user and data folder for all launches and for Task Scheduler.

Source control contains no runtime profile. Set up the server separately and reconnect the cameras and cloud provider there. Back up the data folder privately with TapoSync stopped. Store the recovery kit separately. Avoid running two recorders against the same cameras during migration.

## Recording Schedule

Scheduling starts **off** for each camera. Until you enable it, an enabled RTSP camera records around the clock and Remote Tapo can import all eligible footage. Schedules do not enable a camera, pair an SD card or change the recording settings inside the Tapo app.

1. Open **Workspace → Recording Schedule**, choose a camera and switch on **Enable scheduling**. Export folders keep their existing bandwidth controls.
2. Choose a saved profile or edit the weekly grid. Blue allows capture or download. Black excludes it. Each tile is 30 minutes, from Sunday through Saturday. Tap once to switch a tile or drag across tiles to apply the first tile’s new state. On touchscreens, swipe the time labels to scroll. With a keyboard, use the arrow keys and Space.
3. To reuse the grid, choose **New profile**, name it and adjust the tiles. Use **Save profile** to save the template and the selected camera’s settings together. Use **Save schedule** for a camera-only change. Confirm with the master password on every device, including an approved Tailscale or LAN browser. Unsaved edits have no effect. If someone else has made changes, reload before editing again.
4. To apply a profile to another camera, choose that camera and profile, enable scheduling and save. Changes apply to that camera only. Deleting a profile requires confirmation and leaves existing camera schedules in place as custom grids. **Record 24x7** is permanent. Select it and save to allow every slot, or turn scheduling off and save to keep your grid for later.

**Live Recording Schedule** uses the recorder’s local clock. At a black tile, TapoSync closes the allowed portion of the current segment. If you open Live view during a scheduled break, the recorder streams to your browser without saving, queueing or requesting SD recovery for that interval. It releases the RTSP connection when the last viewer leaves during a break. Capture resumes at the next available keyframe in an allowed slot. Earlier clips and pending backups keep their usual rules.

**Download Schedule** uses the original time on the remote camera. Both manual and automatic Remote Tapo imports request only the selected portions of completed SD clips. For example, if downloads are enabled from 08:00 and a clip spans 07:59:45–08:00:15, only the final 15 seconds are requested. Actual seek precision depends on camera firmware. The separate **Bandwidth** page controls when automatic transfers run and how fast they run, using recorder time. Expanding a schedule can make older footage eligible within the selected date range and retention. Remote Live view is independent.

## Remote Tapo · experimental

1. Use the dashboard on the recorder laptop. In **Cameras**, **Camera 2** defaults to the **Remote Tapo** source and C210 model. Check that model, audio, retention and cloud settings match your intended destination. To use another model, add a Remote Tapo camera profile for it. Keep existing live sources unchanged.
2. Open **Remote Tapo → Enable for this session** and confirm your TapoSync master password. Sign in with the TP-Link ID used in the Tapo app and enter the app or email verification code if requested. Keep MFA enabled. This login is separate from the camera’s local RTSP account.
3. Close other Tapo playback sessions. Select the remote camera, then choose a date in the camera’s timezone. The client queries the past week through today. Choose the matching destination and one completed H.264 clip up to five minutes within retention. Select **Download to Recordings**. Check the picture and sound with **Play**. The original remains on the SD card.
4. Use **Disconnect browser** to end the manual session. Manual access also ends at sign-out, expiration or restart. Remote Tapo is off by default. The feature opens no additional listener. Only the recorder can manage Tapo sessions. Approved, signed-in dashboard browsers can view paired cameras and play imported clips.

### Automatic C225 gap recovery

1. Leave **Home C225** enabled as **Local RTSP**. Use [continuous microSD recording in Tapo](https://www.tp-link.com/uk/support/faq/3927/?app=tapo_website) for full outage coverage. Check that camera time and Windows time agree. Keep the camera powered during router outages.
2. On the recorder laptop, open **Remote Tapo → Enable for this session**, sign in and select the same physical C225. In the **SD gap recovery** panel above the camera list, choose **Enable gap recovery** and confirm your master password. Use the existing camera profile. Adding a separate automatic SD profile for the same camera would download extra footage.
3. Check the C225's **Bandwidth** schedule. Zero pauses recovery. Choose enough bandwidth for the video to catch up. **Disconnect browser** leaves the Windows-protected pairing active across restarts. If prompted, sign in again, select the same camera and choose **Renew recovery access**. **Stop and forget recovery** clears the pairing and pending intervals and keeps saved recordings.

Tracking starts at pairing. Live capture reconnects independently. Once the first new live segment is saved, the recorder compares it with the previous saved video end. It subtracts intervals already in the catalog, including RAM and cloud-only copies. It requests only whole seconds inside the remaining gaps that overlap completed SD recordings. Each request is limited to the camera's configured clip length. It never uses expired archive files to infer outages. A new RTSP disconnect pauses recovery. Internet access is required for the TP-Link relay, even on a local camera.

**Remote Tapo** shows pending time and progress. Use **Recordings → Recovered from SD** to check picture, sound and backup status. Verified clips keep the original recording time, use the camera's storage and encryption settings and qualify for its configured cloud backup even with Motion selected. Cloud backup must be enabled and connected for uploads. The worker retries unavailable intervals within retention, up to 31 days. It cannot restore overwritten footage, time the camera was off or intervals the card did not record. Actual seek precision and simultaneous playback support depend on the camera firmware.

### Automatic SD downloads

On the recorder laptop, select the remote camera and the matching Remote Tapo destination, then choose **Enable automatic downloads**. Confirm with your dashboard master password. This stores a TP-Link session token and camera binding using Windows DPAPI under the recorder’s Windows account. No TP-Link password or MFA code is saved. **Disconnect browser** leaves this separate authorization running. **Stop and forget** removes the saved authorization. If TP-Link expires the session, sign in again, select the camera and choose **Renew access**. Do not disable MFA.

**Today onward** starts at midnight on the day you select it, in the camera’s time zone. It includes clips recorded earlier that day and continues on future dates. The recorder remembers that date across restarts and session renewals. If the camera is offline when you select it, the recorder saves the selection time and resolves the camera date on reconnection. **Full retention window** also includes eligible older footage. Existing automatic configurations keep that behavior until you choose **Today onward** on their Remote Tapo card. New configurations default to **Today onward** in the dashboard. This setting leaves saved files, manual browsing and retention unchanged.

The worker checks for completed clips about once a minute when idle and scans recent history on startup, after outages and every 15 minutes. The search covers the retention window up to 31 days of SD history. It waits 15 seconds after each segment ends and imports completed H.264 clips up to five minutes each. The newest footage is prioritized. Interrupted transfers restart from the SD card and successfully archived timestamps are skipped, including after local rotation. Footage overwritten on the SD card or missed while the camera was off is unavailable.

Set **Bandwidth** for this camera using the recorder clock. The daily and weekend curves limit automatic relay reads in decimal kbps. Zero pauses automatic transfers and an unfinished clip restarts later. Control traffic, protocol overhead and operating system buffering can cause short bursts. Manual downloads and live streams remain outside the schedule. Very low limits can cause relay timeouts. Raise the cap for at least part of the day if the queue grows. For unattended recovery when Windows restarts, configure the startup task below with the same Windows user.

Manual imports run immediately. Leave 1 GiB above the archive reserve and at least 1 GiB in the Windows temporary location. The transfer limit is 256 MiB per clip. Working media is temporarily unencrypted and can remain in a TapoSync-SD- directory under the Windows temporary folder after a hard shutdown. Completed imports go through normal thumbnail generation, audio settings, optional archive encryption and retention. They are treated as events for the configured cloud policy and may be uploaded automatically.

The build downloads pinned source files, trust roots and the MIT license from [Topo](https://github.com/filirnd/topo/tree/422c058f78d2d35bb59bc0cbd7dfb9998844819f), checks their SHA-256 hashes, and generates a reduced playback client locally. It does not install certificates system-wide. This is an unofficial client. Support can vary with the firmware, region and TP-Link service. The packaged app includes TOPO-LICENSE.txt. If preparing a source checkout manually, run the virtual environment’s Python on tools/prepare_remote.py before importing the API or running tests.

## Import exported recordings

* **Import one event**. Save an event from Tapo to your phone or computer. Use **Recordings → Import event**, choose the H.264 MP4 (up to 512 MB) and confirm its start time. TapoSync will copy it immediately. The server checks the configured retention period.
* **Import a batch**. Place fully downloaded files into a dedicated folder the server can read. Change the camera source to **Export folder**, select the folder, enable watching, and save. MP4, MOV, MKV and TS inputs should include YYYY-MM-DD_HH-MM-SS in the filename. An embedded creation timestamp is the fallback and may be the time of export. Use original start times. Write to a temporary extension and rename after completion. Only the selected folder is watched, without recursion. A rejected file can be retried by correcting its name or modification time.
* The bandwidth screen controls the rate of reads from that folder, including a reachable share. An hourly cap of zero pauses reads. Rates use decimal kbps. The server polls about every 15 seconds while idle. File transfer throttling does not affect the phone’s original Tapo download or guarantee packet-level WAN limits. Live RTSP sources do not use this cap.
* A watched folder's status describes the folder connection only. Automatic Remote Tapo recovery is available only with a Remote Tapo source.

## Google Drive sign-in

If Google shows **403 rate_limit_exceeded** at sign-in, its limit applies to the OAuth application. Deleting the local dashboard login will not reset that limit. TapoSync defaults to a personal OAuth client for new Drive connections. The shared rclone client is still selectable. Existing linked accounts keep their configuration.

1. In [Google Cloud](https://console.cloud.google.com/), create or select your own project and [enable Google Drive API](https://console.cloud.google.com/apis/library/drive.googleapis.com).
2. Open **Google Auth Platform** and configure branding, audience and contact email. For personal Gmail use **External**. If testing, add your account as a test user. For continuous unattended operation, set **Audience → Publish app** before connecting. Google [expires external testing refresh tokens after seven days](https://developers.google.com/identity/protocols/oauth2#expiration) for Drive access. Publishing the OAuth consent screen does not publish your files.
3. Go to [Clients](https://console.cloud.google.com/auth/clients), choose **Create client → Desktop app**, and download its JSON. Use the desktop type for the local browser callback. Keep this file private and outside the repository. Do not paste it into chat.
4. On the recorder computer, run the tray app interactively. If the headless startup task is running, stop it first. In **Cloud backup → Manage account → Google Drive → Personal OAuth client**, choose **Desktop OAuth client JSON**, click **Connect Google Drive**, confirm your TapoSync password and finish Google consent. Select **Save settings** and verify a new clip appears in Drive. Then return to your usual startup mode.
5. If an account is already linked and works, leave it connected. To deliberately switch an existing client, remove all Google Drive assignments including the default, save, wait for disconnection, then select **Google Drive** in **Manage account** and choose **Unlink**. Unlinking removes credentials and backup tracking. Existing remote files remain, and the new client may be unable to manage them. Check free space and old backups manually.

The dashboard reads the desktop client ID and secret locally. TapoSync requests only `drive.file`, uses the credentials for both consent and background refresh, and saves them with the token under Windows user protection after Drive verification. Protect the original JSON separately.

## Live view

On **Overview**, select **Live view**. Up to two signed-in viewers can share one camera connection. The player waits for an H.264 keyframe and starts muted. Use the speaker for supported AAC or G.711 audio when camera audio is enabled. Live view uses the dashboard's existing access controls and port.

* **Local RTSP** shares the recording connection or opens a preview on demand during a scheduled pause. The camera must remain enabled. Closing the player leaves scheduled recording unchanged.
* **Remote Tapo** uses the camera paired through **Remote Tapo → Enable automatic downloads** on the recorder. Already paired cameras are ready, even without saved clips. The recorder requests HD video from Tapo only while someone is watching. It keeps preview data in memory and never saves or uploads it. **Stop and forget** removes this access. If the session expires, use **Renew access**.
* Some Tapo firmware shares one connection for live viewing and SD playback. Live view waits for ongoing manual imports or gap recovery. Automatic SD downloads on that camera yield to Live view and retry unfinished clips from the beginning after the last viewer leaves, subject to the schedule and retention window. The camera keeps its own SD recording settings. Live video uses internet bandwidth outside the hourly download limit. Close the player when finished, especially on slow connections.
* Remote compatibility depends on camera firmware and the Tapo relay. H.265 and additional media encryption are unsupported. Folder cards still play the latest recording. Open **Recordings** to play saved footage from any camera.

### RTSP timing and playback

Choose **Standard NUT** or **Direct MP4** in camera settings or under **Cameras → RTSP recording engines**. Confirm the change on the recorder. Changing just the engine or fallback applies at the next clip boundary. At seven or more configured RTSP cameras the dashboard suggests Direct MP4 and leaves your selection unchanged.

* **Standard NUT** is the default. It stages camera packets and prepares the MP4 after each segment.
* **Direct MP4** copies H.264 video into roughly one-second MP4 fragments and handles AAC or G.711 audio during capture. Local First writes to disk and requests a disk sync about every three seconds. Unencrypted clips become the final MP4 by rename. Encryption still requires another write. RAM First and Cloud First use the shared buffer and can spill to disk.
* **Automatic fallback** defaults on. A writer failure switches that camera to NUT at a usable keyframe. The warning appears on the camera and in Activity log. The saved preference remains Direct MP4. Restart or change the engine to retry. On a disconnect the writer tries to close the partial clip. On restart TapoSync recovers complete fragments left on disk and retains unusable files for inspection. Unsynced fragments, incomplete data and RAM-only clips can be lost.

**Overview → Storage Statistics** shows completed video volume by camera and source. Select one, seven, fourteen or thirty days, six months or one year including today in recorder time. Tracking starts with this update. The totals survive rotation and deletion. SSD includes fallback files and excludes staging writes. Cloud totals count verified uploads by provider, including SD footage and recovered gaps. These figures measure activity, not current free space or device wear.

Live capture checks audio and video packet times before recording and preview. When timestamps repeat, jump or reset, the recorder estimates the next timestamp using the encoded frame rate or audio samples. Video is still copied without re-encoding. The recorder logs timing corrections in **Activity log** at most once per 15 minutes per connection. Each clip starts on a keyframe, so a 30-second target can run longer. A real interruption can still leave a gap. Timestamp correction cannot recreate pictures that never arrived or repair frames missing from older files.

## Finding, playing and saving recordings

Open **Recordings → All dates** to see the recording calendar. Blue squares mark days with matching clips on the server or in a verified cloud backup. Dates use the recorder's local clock and follow the camera and recording filters. Each clip counts once across all locations. A day loses its highlight when its last matching copy disappears from the catalog.

**Find a time.** Pick a day, then drag the blue hour hand or green minute hand. Each full turn of the minute hand moves the clock one hour forward or backward. At midnight the clock wraps within the selected date. Use AM/PM to change halves of the day or type in the time field. Setting a time with **All dates** selected chooses today on the recorder. The first page shows up to two earlier matches that day and then matching clips in chronological order. Use **Later** for more. Clear the time to return to newest first.

**Continuous playback.** Open a thumbnail to follow that camera forward, including beyond the current page, date or search filter. The player flags gaps over two seconds and skips missing intervals. Compatible H.264 clips with optional AAC audio share one buffered timeline. Large files, track changes, compatibility playback and browsers without MediaSource may pause briefly between clips. Slow cloud downloads can also cause buffering. Use **Continuous** to switch to single-clip playback. **Save clip** downloads the currently displayed recording. Speeds range from 1× to 16×. Some browsers mute audio at high speeds.

During playback the browser prepares up to one upcoming clip at 1–2×, two at 3–4× and three at 8–16×. It requests one at a time with a 32 MiB budget based on catalog sizes. Larger clips and compatibility conversions wait until needed. Pausing stops new speculative video requests. If the next clip cannot join the timeline, the player finishes the buffered footage and uses individual MP4s for the rest of the session. If the playing video itself fails, the player tries to resume at the same point. Close and reopen the player to try the timeline again.

**Export selected clips.** On the recorder or in an approved Tailscale browser, use **Select** or **Select page** for local, RAM, Google Drive or MEGA videos. Select up to 1,000 clips across cameras, dates and pages, then tap **Import**. Selections last until cleared, locked or refreshed. Selecting a clip does not protect it from rotation. With no selection the arrow imports an external MP4 into Recordings.

| Output format | What you get |
| --- | --- |
| Save recordings separately | Each original, playable MP4 in its camera folder. This is the default. |
| Merge into one video per camera | Joins clips in recording order, skipping gaps. The clock in the video may jump. |
| Merge continuous sequences only | Groups clips by camera. Starts a new video after an unavailable clip or a gap or overlap greater than two seconds. |

Both merge modes copy encoded video and audio without re-encoding. A change in track format starts a new MP4. Select **Include timestamp index** to get `Timestamps.txt` with the original times in the recorder's time zone, offsets in each output, source names and gaps. If a clip is damaged, try saving the originals separately.

**Save on the recorder.** Browse to an existing folder outside the managed archive, app data and watched folders. Confirm your master password and choose **Import recordings**. Keep the dialog open until it finishes. Each export creates a fresh subfolder grouped by camera. The last successful destination is remembered on this recorder. Copies are **unencrypted** and outside automatic cleanup. Use a private folder and check free space. Stopping an export leaves completed files in place.

**Download on a phone.** Use the existing Tailscale HTTPS dashboard in an approved browser. Choose **This device · Browser downloads**, enter your master password, tap **Prepare download**, then tap **Download** within 60 seconds. The link works once in that session. Keep Tailscale connected and stay signed in. Chrome controls the download location. One clip without an index downloads as MP4. Everything else streams as a single uncompressed ZIP. Check for `Unavailable.txt` or `INCOMPLETE.txt` before relying on an export. TapoSync runs one low-priority export at a time, reads one clip at a time and uses temporary storage for large cloud or decrypted clips.

**Save to the recorder from your phone.** First export to your chosen folder on the recorder. There, open **Security → Tailscale → Save to recorder from Tailscale** and confirm the folder. On your phone, choose **Recorder · Approved folder**. Remote browsers cannot browse the recorder's drives or enter another path. Changing the destination locally revokes approval. Turning Tailscale off stops remote exports, invalidates links and revokes folder access. Previously saved copies remain.

**Optional Google Drive sync.** Create a dedicated local export folder outside the recording archive. In [Drive for desktop](https://support.google.com/drive/answer/10838124?hl=en), open **Settings → Preferences**, add the folder under **Folders from your computer**, choose **Sync with Google Drive** and save. Check **Computers** in Drive with the same account. Keep access restricted. This sync uses your Drive quota independently of TapoSync's camera backups and can propagate deletions. Avoid syncing the app data or live recording folders.

**Delete local.** On the recorder laptop, choose **Delete local** for one clip or up to 96 eligible local copies across your selection and confirm with the master password. Protected clips, active uploads and videos held only in RAM are skipped. Deletion permanently frees the local video space. A clip without a verified backup disappears from TapoSync and any queued upload is canceled. A backed-up clip keeps its thumbnail and cloud playback. Google Drive, MEGA and camera SD files remain untouched by this action. Automatic cloud cleanup follows its own retention and quota rules.

## Storage and backup

In **Cameras → Configure**, choose **Recording storage** independently for each camera. Hover over a choice or focus it with the keyboard to see how it works. Changing modes applies to new recordings. Existing local archives keep their retention rules.

| Recording storage | While recording or downloading | After the clip is ready |
|---|---|---|
| Local First (default) | Stage on disk for better crash recovery | Keep the local video and upload eligible clips |
| RAM First | Stage and package in memory when possible | Keep the finished local video and upload eligible clips from disk |
| Cloud First | Stage in memory and prioritize upload to the assigned account | Release the video buffer after the remote size and object ID are verified and the catalog is updated. Keep thumbnails locally |

**Cloud mode** determines which clips qualify. Use **Full backup** to send every clip. Cloud First keeps ineligible footage locally. With no provider selected, recording continues locally. An unlinked, full or unavailable provider, slow uploads and memory pressure can leave a temporary SSD copy. The app retries eligible uploads and removes only its unprotected fallback after successful verification. Protect important clips before rotation. For a permanent local recording history, use Local First or RAM First.

**Storage → RAM buffer** shows Windows memory availability and sets a shared recording budget in 32 MB steps. The starting target is 256 MB. Two configured cameras have a 128 MB minimum and a 1024 MB ceiling when memory permits. Each extra camera adds 64 MB to the minimum and 256 MB to the ceiling, capped at 2048 and 4096 MB respectively. The slider also considers available physical memory. No memory is preallocated. At 75% usage the app starts moving pending uploads to disk. Under low memory or when a recording will not fit, it uses disk staging. Processing, the browser, encryption and the uploader can temporarily use additional memory. Windows paging, thumbnails, settings and catalog updates still cause some SSD writes.

**Recordings** lists each tracked location, including copies on previously assigned providers. Playback and Save clip prefer a local file, then the pending RAM copy, then a verified cloud copy from a linked account. If needed, try compatibility playback. Plain cloud playback supports byte ranges. Encrypted clips are authenticated in memory before playback. A disconnected account or externally deleted file can make a catalog entry unavailable. Unlinking an account removes its tracking records and leaves the remote files intact.

Choose **Configure → Camera color** to pick a preset or a custom color. The storage bars in Overview, Storage and Cloud backup show each camera's share of the allocated space in camera order. Gray is unused allocation. The legend lists the size for each camera. Local totals count archived recordings still on disk. Google Drive and MEGA count successful copies tracked by TapoSync, even after the local copy expires or you change destinations. Files outside TapoSync and changes made directly in the provider are not reflected in those totals.

The local recorder preserves the H.264 bitstream. AAC audio is copied when present and other audio is converted to AAC for playback. Segments begin at keyframes, so nominal 10, 30 or 60 second cuts vary. Start times use the Windows host clock. Each camera has its own year/month/day folders and timestamp-only MP4 and JPEG names. The three-day setting is a maximum age. Local and cloud storage rotate independently. Available recording time depends on the combined bitrate and usable space.

| Camera cloud mode | Upload policy |
| --- | --- |
| Hybrid Continuous (default) | Keep recent footage for 12 hours by default, then prioritize motion and adjacent segments until the age limit |
| Full backup | All segments until the age limit |
| Motion only | Detected events and adjacent clips |
| Local only | Disable cloud management for this camera, leaving existing remote files untouched |

Hybrid and Motion use changes in sampled frames. Shadows, lighting and camera movement can generate false positives. Brief or distant movements may be missed. Exported events count as motion. Use Full backup when every segment matters. Pins protect existing copies from automatic rotation and can fill the disk. Pinning cannot recover a deleted file.

For each provider, open **Cloud backup → Manage account**, enable **Automatic cloud cleanup** and save. Deletion is permanent and can remove your only video copy. The recorder checks the installation path, provider object ID and size. It removes expired clips and makes room for incoming footage starting with the oldest eligible recordings on the oldest day. It stops when enough space has been reclaimed. Google Drive and MEGA deletions bypass Trash. Existing trash, unrelated files, protected clips and originals on the camera or in the export folder stay untouched.

Under **Cloud backup**, give both cameras the same destination to share one account, or select Google Drive for one and MEGA for the other. **Manage account** selects the account to connect or configure. **Default destination** applies to cameras without an override. Choose **No cloud** for a camera to pause its uploads. Local only mode also disables uploads. Each provider has a separate limit, reserve, cleanup switch and retry queue.

**Switching providers** starts a new upload window for each camera that changes drives. Only clips starting from the saved switch time qualify. A recording already underway at the switch and older SD recordings downloaded later are kept locally under normal retention rules. The recorder saves pending RAM clips locally before committing the change. Transfers already in progress can finish at the old destination. Unchanged cameras keep their queues. Pausing and resuming the same drive preserves its original window. A first assignment can include existing eligible footage. Earlier versions did not record switch times, so after upgrading, tracked backups on another drive are skipped but old local-only footage may still be queued.

Switching does not move or erase existing copies. With **Automatic cloud cleanup** enabled, when a newer upload needs space the oldest unprotected TapoSync footage on that account can be removed, including clips from cameras that have since moved. Earlier assignments are not cleaned up just because a camera switched. Pin clips you want to keep.

For Google the suggested limit is 15 GB and for MEGA it is 20 GB. Both default to a 2 GB reserve. Set **Reserve (GB)** to zero to use all available space up to the configured limit. Fractional GB values are allowed. Keep some free space on a shared Windows volume. The cloud bar shows the configured limit minus that reserve. Other account usage can shorten coverage. The app queries free space. With cloud cleanup disabled, new uploads pause at the reserve. The queue prioritizes recent clips after an outage. On extreme disk pressure the server can evict unprotected, unuploaded clips after exhausting other options. The activity log records this. Thumbnails, incomplete files and database space are additional overhead.

### Upload queues

Each linked provider has a separate queue and daily counters in **Overview**, **Storage** and **Cloud backup**. Today follows the recorder's calendar. Counters start when this version is installed and survive restarts. They count verified uploads, uploaded file bytes, confirmed cloud deletions and failed worker attempts. A single file may need multiple attempts. The queue includes delayed retries.

**Clear queue** is available on the recorder with master password confirmation. It skips earlier recordings for all cameras using that provider, including older SD footage imported later. The cutoff uses the recording start time and survives a restart. Active uploads may finish. Pending RAM clips are saved locally first. If that fails, check disk space and retry. Clearing leaves existing files in place and does not clear another provider's queue. Normal retention, disk pressure and automatic cloud cleanup still apply. Export important footage before it expires. Clearing cannot bypass a provider cooldown.

### Adaptive cloud uploads

Open **Cloud backup → Manage account** on the recorder. Choose Google Drive or MEGA, select an upload profile and save. Existing installations start with **Balanced** for both providers. Profiles, learned speeds and cooldowns are independent. The uploader picks the newest eligible recording by its original start time, whether on SSD or in RAM. An older SD import keeps its original time. A new arrival gets priority at the next batch boundary. An active transfer can finish first. A clip in retry delay or too large for the account allocation does not hold up eligible clips.

| Profile | Behaviour |
| --- | --- |
| Conservative | One upload for this provider, with longer gaps and limited acceleration. |
| Balanced | Starts with one and can try a second after repeated successful samples. |
| Performance | Shorter gaps and earlier parallel transfers during catch-up. |

The recorder allows two uploads across both providers and targets a combined 70 Mbps by default. Set **Shared upload limits** to adjust those values. Rclone applies the bandwidth setting to outbound transfers. Short bursts and protocol overhead can differ from the target. **Slow down on battery** is enabled by default. Sustained high CPU use, low memory or critical battery always restrict new work. Parallel uploads require room for both clips. With automatic cleanup enabled, the worker can prepare space for a second clip by retiring at most one additional eligible older recording of up to 32 MiB. Protected files and unrelated data remain excluded.

The controller checks throughput, completion time, queue movement and failures in one-minute samples. Its operating modes are Idle (empty), Normal (1–10), Catch-up (11–100), Recovery (101–500), Emergency (over 500 or storage pressure) and Cooldown. It reduces speed when a faster trial stops helping. **Remember learned speed** stores the proven level on this recorder. Disable **Adaptive uploads** for a manual gap with one upload for that account. Newest-first ordering and provider cooldowns still apply.

Open **Transfer details** on a provider card for measured throughput and hourly rates over up to five recent minutes. The first sample takes about a minute. Time remaining is an estimate based on net progress after incoming footage. A growing or paused queue has no reliable completion time. The request target controls dispatch to Rclone. One operation can make several network requests. Rclone also has hard transaction ceilings of 20 per second for Drive and 10 for MEGA where supported. These are recorder safety limits, and actual provider limits can vary.

**Rate limited** or **Transfer quota** means the affected worker pauses and retries automatically. It honors a retry delay when available, increases the pause on repeated limits and gradually speeds back up after success. The other provider runs independently. **Quota reached** indicates insufficient usable storage. Check the reserve, free space, protected clips and cleanup settings. A transfer limit alone never requests deletion.

## Portable system backups

1. On the recorder, connect Google Drive, MEGA or both in **Cloud backup**. A backup destination can differ from the video destinations.
2. Open **Windows host → System configuration backup → Create recovery key**. Confirm the dashboard password and save the separate `TS1-` key offline or in a password manager. Anyone with the key and a backup can read the camera credentials. Keep the key away from the backup folder. It cannot be recreated from a replacement installation.
3. Save **Backup settings**. Select a destination, automatic backups, recording catalogue and a retention count of 3, 5 or 10 verified files per account. Automatic backups start after setup. Use **Back up now** for an immediate cloud copy or **Download backup** for a local encrypted `.tsb` file. Check the last verification for each destination.
4. If recording encryption is enabled or older encrypted clips are present, also export the separate media recovery kit in **Security**. Keep the password used at the time of that export. The system backup key alone cannot unlock encrypted videos.

The recorder checks configuration changes after about a minute of inactivity, scans for catalogue changes every six hours and verifies the latest backup daily. Automatic operation continues while the dashboard is locked. A disconnected destination retries independently. A manual request can create a new version even if settings have not changed. Each version includes the configuration and, when enabled, its catalogue in one authenticated AES-256-GCM file. Files live in `TapoSync/System Backups`. Only verified backup versions tracked by this installation are eligible for backup rotation. Video retention does not manage this folder. If the account fills up, free space and check verification again.

Included settings cover cameras, saved RTSP credentials, Tapo device access, SD download start dates, recording profiles and schedules, bandwidth limits, cloud routes and cutoffs, retention preferences, storage limits, recording engines and dashboard idle time. The optional catalogue includes recording timestamps, pins, locations, cloud object identifiers and SD download history. It excludes the videos themselves, dashboard login and password hash, approved browsers, network access, cloud credentials, pending upload jobs and the media encryption key. The file size limit is 16 MiB compressed and 48 MiB before compression.

### Restore on a replacement Windows recorder

1. Stop the original recorder before transferring its cameras and cloud recording folders. Create a new dashboard login on a fresh installation. Keep LAN and Tailscale disabled. Choose the new archive in **Storage** before restoring. Optionally copy your camera folders into that archive without replacing its `.taposync` marker.
2. Open **Windows host → Restore backup** on the new recorder. Choose a local file, or link the original cloud account and select a version from the list. For Google Drive use the original OAuth client if possible. If the file is missing from the list, download it from Drive and use the local file option.
3. Enter the original system recovery key and the new dashboard password. Review the timestamp, cameras, storage, RAM and expected copies. Supply the separate media recovery kit and export password if prompted. Only enable local matching for files you copied. Matching uses the relative path and byte count, and normal retention applies immediately.
4. Confirm the transfer. Saved cameras can resume automatically. Folder cameras stay paused for review. Reconnect missing cloud accounts and sign in to Tapo again if the saved authorization has expired. Check playback before re-enabling automatic cloud deletion. The catalogue reflects the last snapshot. Actual cloud object IDs and sizes are checked on access. Missing local files do not appear as local videos.
5. Configure backups on the new recorder with its own recovery key. Retain the original key for older files. Reconfigure remote access and Windows startup separately if needed.

## Security

The top bar shows recorder date and time in 24-hour format, including when viewed from another time zone. Click the **TapoSync** logo above **Workspace** or the top **Lock** button to sign out of this dashboard. Recording and cloud workers continue.

The dashboard, API, playback, downloads and thumbnails require a signed-in session. Setup is restricted to a launch from the recorder. Sign in and open **Security** to manage access.

* **Sign-in & lock** defaults to 15 minutes of inactivity. Choose 1, 5, 10, 15, 30 or 60 minutes. A session lasts up to 12 hours. Use **Lock dashboard** when you leave. Background dashboard refreshes do not extend access. Five failed checks from one IP within five minutes trigger a cooldown. Login and confirmation failures share a counter that survives app restarts.
* **Password changes** default to the recorder laptop at `127.0.0.1`. To choose another laptop, first approve its browser over the optional private LAN below. Choose **Select laptop** next to its IP in **Authorized browsers**. That browser must keep its cookie and use that same IP. Reserve its IP in your router. Only the currently selected laptop can change the password. Changing it requires the old password and signs out every browser. The recorder owner can reassign the laptop with the current password. Revoking the selected browser returns password changes to the recorder.
* **Security activity** lists recent successes, failures, playback, downloads and changes. The recorder displays the last 120 events. At startup it removes entries older than 90 days. The local database is not tamper-proof. **Network exposure** shows active TCP listeners owned by the app and its helpers. The default dashboard uses only `127.0.0.1:8765`. Cloud helpers can temporarily listen on other loopback ports. This is not an inventory of other Windows services.
* The recorder requires password confirmation for sensitive actions including camera configuration, storage changes, cloud linking, pin changes, encryption and browser management. Master passwords are hashed with Argon2id. Windows protects saved camera credentials, cloud credentials and the separate archive key using [DPAPI](https://learn.microsoft.com/en-us/windows/win32/api/dpapi/nf-dpapi-cryptprotectdata). Keep the recorder account and recording drive private. Anyone with control of that account or Windows administrator access can potentially read files or modify the app. Use Windows disk encryption where available.

### Optional recording encryption and recovery

Before recording, open **Security → Recording encryption → Enable encryption**. This setting starts off. It protects newly finalized videos and local thumbnails with AES-256-GCM and uploads the encrypted video bytes. The dashboard decrypts authorized playback, and **Save clip** exports a normal video. Earlier files, temporary or damaged capture files, original imports, downloaded plaintext exports and catalog metadata are outside this protection. Disabling it leaves previously encrypted files encrypted.

Immediately choose **Back up recovery key**. Keep the downloaded `TapoSync-recovery.key` in a separate, secure place away from the recorder and cloud recordings. The kit only recovers footage. Store the password used at export separately. After a password change, export a fresh kit. Older kits still work with their original password. Loss of both the Windows profile and the kit can make encrypted recordings unrecoverable.

Test recovery on a trusted computer using a downloaded `.mp4.enc` file and the supplied **Recover.py**. With Python 3.12 installed, run the following from the folder containing the utility and copies of the two files. Substitute the actual filenames. Enter the export-time master password when prompted. The output must be a new file.

```powershell
python -m pip install "cryptography>=44"
python Recover.py TapoSync-recovery.key clip.mp4.enc restored.mp4
```

## Load shedding and restart

* On battery power at 10% or below, or when Windows reports a critical battery, the recorder tries to flush queued video to the SSD and switches new data to disk until the low-battery condition clears. This requires a working recording drive and time to write before power is lost.

* Normal shutdown flushes pending video to the SSD when available. Abrupt power loss can destroy any clip still only in RAM, including the current segment. On restart the recorder reconciles unfinished RAM entries. Paired C225 cameras queue lost intervals for SD recovery. Automatic SD downloads can rediscover missing footage within their selected date range and retention period.

* Camera or router offline — RTSP retries after 2, 4, 8 seconds and so on up to 60 seconds. Recent segments around an interruption are treated as events. A partial segment is closed when possible. No system can recover images that an unpowered camera never captured.
* Internet offline — local recording continues while the LAN is available. Eligible pending uploads are derived from the persistent SQLite catalog, and failures retry. A partial watched-folder import resumes from its saved byte count if its source has not changed.
* Server shutdown — on startup the recorder checks its heartbeat and attempts to finalize interrupted NUT segments. It keeps failed fragments with a .damaged extension for review. Paired C225 cameras check for independent SD footage after live recording resumes. Other live cameras require manual recovery. Recovery cannot guarantee the last frames.
* Keep the Wi-Fi access point, router and camera on backup power if continuous operation is important. The server must remain awake. Its battery cannot power the cameras or router. Validate battery life and behavior on return of AC power. Never rely on a recording status alone. Test playback and cloud retrieval.

### Start after reboot

The recorder and backup queue start independently of dashboard sign-in. Closing or locking the dashboard leaves recording active while the tray app runs. To start recording before Windows sign-in, finish initial setup, verify the saved configuration after restarting, and stop TapoSync from its tray menu.

For an installed copy, open **PowerShell as Administrator** under the same Windows user that configured TapoSync and run the following. For a portable copy, run the script from the extracted application folder.

```powershell
Set-Location "$env:LOCALAPPDATA\Programs\TapoSync"
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\StartOnBoot.ps1
```

Use your Windows account password at the local Task Scheduler prompt. The task runs before interactive sign-in and permits battery operation. The dashboard password is separate. Leave the LAN argument blank for recorder-only access. If the laptop loses all power, it must power back on and boot Windows for the task to run.

Start that task in Task Scheduler, or reboot to test. Open http://127.0.0.1:8765 from the server. This unattended mode does not show a tray icon. Stop the task before changing between unattended and tray use, authorizing Google, updating the installation or moving files. Disable or remove the task through Task Scheduler to revert. Keep the selected recording path and PC clock stable.

### Tailscale access from a phone or laptop

Tailscale access and LAN access are independent and both are off by default. Use the regular Windows Tailscale installation on the recorder and connect the other device to your tailnet. If the recorder starts before Windows sign-in, configure [Run unattended](https://tailscale.com/docs/how-to/run-unattended) in Tailscale. You can leave the TapoSync LAN launch option blank.

1. On the recorder open **Security → Network exposure → Tailscale access**. Confirm with the master password. TapoSync saves this preference in the local profile. It can be switched off the same way without restarting the recorder.
2. Wait for **Listening** and copy the HTTPS link to the other device. It uses only the recorder's verified Tailscale IPv4 address and TCP port 8443. If Tailscale is disconnected at boot, TapoSync waits and retries automatically. A changed IP produces a new URL and certificate.
3. Expand **Verify HTTPS certificate** on the recorder. The certificate is self-signed. Before entering credentials, compare the certificate's SHA-256 fingerprint with the value on the recorder. If needed transfer the downloaded public certificate to your device over a trusted channel. Never share the private key or bypass a mismatched fingerprint.
4. Sign in on the other device. Match its request code and Tailscale IP under **Security → Authorized browsers** on the recorder, approve it and sign in again. Remote access uses the existing browser approval and idle lock. Approved browsers can edit recording schedules with the master password. Other recorder administration, local deletion and password-laptop selection remain unavailable over Tailscale.

Switching off signs out Tailscale sessions. Browser approvals remain until revoked. If the link is unreachable, check that both devices are connected, the tailnet policy permits the client to reach TCP 8443 and the recorder allows incoming Tailscale connections. Keep Windows Firewall enabled. If a rule is needed, restrict it to TapoSync, the Tailscale interface and your intended client addresses. TapoSync does not configure firewall rules, port forwarding, Serve or Funnel.

### Optional access over the home LAN

LAN is off by default. No firewall, router or startup changes are made when you open TapoSync. Use only a trusted private network. Never port-forward this dashboard or RTSP. Keep Windows Firewall enabled.

1. Complete first-time login on the recorder. Only if LAN access is required, stop the tray app and launch `.\TapoSync.exe --lan 192.168.1.20`, substituting the recorder's reserved private IPv4 address. For the boot task use `-LanAddress 192.168.1.20` when registering it. Only explicit private IPv4 addresses are accepted. Restart without that option to disable LAN. Update the boot task too if applicable.
2. The optional listener uses HTTPS port 8443 on that address. Verify and trust the public certificate from `%LOCALAPPDATA%\TapoSync\lan.pem` on your client before entering credentials. Keep `lan-key.pem` private. The generated certificate is self-signed. If Windows Firewall requires a rule, restrict it to the private profile and the intended client addresses.
3. From the client open `https://192.168.1.20:8443` with your recorder’s IP. Enter the same login and a recognizable browser name. On the recorder, open **Security → Authorized browsers**. Match the displayed request code and IP, then approve with your master password. Sign in again on the client. After a client IP change or clearing cookies, approval is required again. Revocation invalidates that browser’s sessions.
4. LAN clients can view, download, import and pin footage, and edit schedules with the master password. Other camera, storage, cloud and access administration remain on the recorder. The old pairing key no longer grants access.

### Updating the server

Keep the recording directory and data folder outside the checkout and back them up privately. Use the same Windows account. Install this version with the existing BAT first. After that, open **Windows host → Check for updates** on the recorder. An installed Git build with a clean main branch and the expected GitHub origin can install a checked revision after master password confirmation. This runs code from that repository. Review the changes before installing. The updater accepts only a fast-forward to the checked revision, builds and tests before stopping capture, then uses the existing installer and restart process. The existing BAT remains available with the same commands.

~~~bat
git pull --ff-only
if errorlevel 1 exit /b 1
powershell.exe -NoProfile -ExecutionPolicy RemoteSigned -File .\tools\package.ps1 -Install
~~~

The installed recorder stays up during compilation and testing. After a successful build the installer stages the release, stops only the installed TapoSync process, replaces it, restarts the recorder task if it was running and opens the desktop TapoSync shortcut. Older releases lack the shutdown signal, so the first upgrade may interrupt the current segment. Later versions close gracefully. A running portable copy in the build output folder must be closed separately. The update never powers off a camera.

The installer first verifies the new files and checks that the installed recorder owns the local dashboard and responds. It then removes obsolete application files and keeps the preceding release in %LOCALAPPDATA%\Programs\TapoSync-Rollback. Reinstalling an identical package keeps the same rollback. If the new recorder fails to start, the installer restores the previous program files. An interrupted recovery can leave a temporary staging directory for manual recovery.

Cleanup checks the recorded SHA-256 hashes of packaged files. It leaves untracked files and locally modified obsolete files alone. The first update from an older installer recognizes known program paths and generated dashboard bundles, so some older files without a verifiable inventory may remain. The installer does not rotate or clean the recording archive, profile database, credentials, or settings. Normal recording retention and cloud cleanup still apply. The rollback folder contains program files only and does not replace your private profile backup.

## Developer checks

Run the packaging script from the repository root. Its generated files under dist are replaced on a rebuild. After building, run `.\.venv\Scripts\python.exe run.py` for a source launch. Stop all recorder instances before running `.\.venv\Scripts\python.exe -m tools.smoke` for a packaged restart test using a disposable profile. The optional `tools.rtsp_test` requires a verified MediaMTX executable in `bin\localtest` for a loopback-only outage simulation. Test media uses generated patterns and tones.

The bundle includes [FFmpeg via imageio-ffmpeg](https://github.com/imageio/imageio-ffmpeg), [PyAV](https://github.com/PyAV-Org/PyAV), [rclone](https://rclone.org/), React, Lucide, Inter and Manrope. FFmpeg is distributed under its applicable GPL terms. See [FFmpeg source](https://ffmpeg.org/download.html), [Gyan builds](https://www.gyan.dev/ffmpeg/builds/) and [rclone source and license](https://github.com/rclone/rclone/tree/v1.76.1). Review third-party licenses before redistribution.
