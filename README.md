# CatTV Stream Check

This repository is a separate workspace for checking IPTV playlist endpoints.
It does not modify the existing `tvbox-config` repository.

## Add your playlist

Upload your current candidate playlist to this exact path:

`live/live.m3u`

Keep the original source/author attribution in the playlist and any accompanying
README/license notices. Only use streams you are authorized to access.

## Run the check

1. Open the **Actions** tab.
2. Select **Check CatTV streams**.
3. Click **Run workflow** and confirm.
4. When complete, open the run and download the artifact
   `cattv-stream-check-results`.

The artifact contains:
- `reports/status.csv`: per-channel check results
- `reports/summary.txt`: totals and limitations
- `live/live.checked.m3u`: candidate list containing only PASS results

## How to interpret results

- `PASS`: an HLS playlist and its first media item were reachable from the GitHub runner.
- `PARTIAL`: the endpoint responded, but a media item could not be verified or the
  response was not recognized as HLS.
- `FAIL`: this runner could not verify the endpoint.

These checks are not full playback tests and do not establish stream stability,
picture quality, geographic availability, or licensing. GitHub runners are not
located on your home network, in mainland China, or on your US-LAX VPS. A failed
result may be caused by region restrictions, anti-hotlinking, temporary errors,
or expired tokens. Do not delete a channel solely because it is marked FAIL.

The original `live/live.m3u` is never overwritten.
