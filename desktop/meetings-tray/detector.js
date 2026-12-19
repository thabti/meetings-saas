/**
 * Privacy-first macOS meeting detector (inspired by Anarlog).
 * Detects active calls in Zoom, Google Meet (Chrome/Arc/Brave/Safari),
 * Microsoft Teams, FaceTime, Webex, and Slack Huddles with low CPU overhead.
 */
'use strict';

const { execFile } = require('child_process');

function runCmd(bin, args, timeout = 2500) {
  return new Promise((resolve) => {
    execFile(bin, args, { encoding: 'utf8', timeout }, (err, stdout) => {
      resolve(err ? '' : String(stdout || '').trim());
    });
  });
}

async function detectProcessCall() {
  if (process.platform !== 'darwin') return null;
  const out = await runCmd('ps', ['-eo', 'comm']);
  if (!out) return null;
  // CptHost only runs when Zoom is actively in a meeting
  if (/\/CptHost$/m.test(out)) return { app: 'Zoom', title: 'Zoom Meeting' };
  if (/\/FaceTime$/m.test(out) && /avconferenced/m.test(out)) return { app: 'FaceTime', title: 'FaceTime Call' };
  if (/\/Cisco Webex Meetings/m.test(out)) return { app: 'Webex', title: 'Webex Meeting' };
  return null;
}

const BROWSER_SCRIPT = `
set found to ""
repeat with bName in {"Google Chrome", "Arc", "Brave Browser"}
  if application bName is running then
    try
      tell application bName
        repeat with w in windows
          repeat with t in tabs of w
            set u to URL of t
            if u contains "meet.google.com/" and u does not end with "meet.google.com/" and u does not contain "/landing" then
              return "Google Meet||" & (title of t)
            else if u contains "teams.microsoft.com" and (u contains "meetup-join" or u contains "/calling/") then
              return "Microsoft Teams||" & (title of t)
            else if u contains "zoom.us/wc/" or u contains "zoom.us/j/" then
              return "Zoom||" & (title of t)
            else if u contains "app.slack.com/huddle" then
              return "Slack Huddle||" & (title of t)
            end if
          end repeat
        end repeat
      end tell
    end try
  end if
end repeat
if application "Safari" is running then
  try
    tell application "Safari"
      repeat with w in windows
        repeat with t in tabs of w
          set u to URL of t
          if u contains "meet.google.com/" and u does not end with "meet.google.com/" then
            return "Google Meet||" & (name of t)
          end if
        end repeat
      end repeat
    end tell
  end try
end if
return found
`;

async function detectBrowserCall() {
  if (process.platform !== 'darwin') return null;
  const out = await runCmd('osascript', ['-e', BROWSER_SCRIPT], 3000);
  if (!out || !out.includes('||')) return null;
  const [app, rawTitle] = out.split('||');
  const title = (rawTitle || app)
    .replace(/^Meet\s*[-–—]\s*/i, '')
    .replace(/\s*[-–—]\s*Google Chrome$/i, '')
    .trim();
  return { app: app.trim(), title: title || `${app.trim()} Call` };
}

class MeetingDetector {
  constructor({ onStart, onStop, onTick } = {}) {
    this.onStart = onStart || (() => {});
    this.onStop = onStop || (() => {});
    this.onTick = onTick || (() => {});
    this.timer = null;
    this.active = null;
    this.hits = 0;
    this.misses = 0;
  }

  start(intervalMs = 5000) {
    this.stop();
    this.timer = setInterval(() => this.poll(), intervalMs);
    this.poll();
  }

  stop() {
    if (this.timer) clearInterval(this.timer);
    this.timer = null;
  }

  async poll() {
    const found = (await detectProcessCall()) || (await detectBrowserCall());
    if (found) {
      this.misses = 0;
      this.hits++;
      if (!this.active && this.hits >= 2) {
        this.active = { ...found, startedAt: new Date().toISOString() };
        this.onStart(this.active);
      } else if (this.active && found.title && found.title !== this.active.title) {
        this.active.title = found.title;
      }
    } else {
      this.hits = 0;
      if (this.active) {
        this.misses++;
        // 4 consecutive misses (~20s) confirms the meeting actually ended
        if (this.misses >= 4) {
          const ended = this.active;
          this.active = null;
          this.misses = 0;
          this.onStop(ended);
        }
      }
    }
    this.onTick(this.active);
  }
}

module.exports = { MeetingDetector };
