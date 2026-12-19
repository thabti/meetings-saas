/**
 * Privacy-first macOS meeting detector (inspired by Anarlog).
 * Checks running processes via `ps` FIRST so AppleScript NEVER triggers
 * macOS "Where is <App>?" dialogs for browsers that aren't installed.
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

function makeChromiumScript(appName) {
  return `
tell application "${appName}"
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
return ""
`;
}

const SAFARI_SCRIPT = `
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
return ""
`;

async function detectActiveCall() {
  if (process.platform !== 'darwin') return null;
  const psOut = await runCmd('ps', ['-eo', 'comm']);
  if (!psOut) return null;

  // 1. Native meeting apps (zero AppleScript needed)
  if (/\/CptHost$/m.test(psOut)) return { app: 'Zoom', title: 'Zoom Meeting' };
  if (/\/FaceTime$/m.test(psOut) && /avconferenced/m.test(psOut)) return { app: 'FaceTime', title: 'FaceTime Call' };
  if (/\/Cisco Webex Meetings/m.test(psOut)) return { app: 'Webex', title: 'Webex Meeting' };

  // 2. Only query browsers that are ACTUALLY running in `ps` (never triggers "Where is Arc?")
  const runningBrowsers = [];
  if (/\/Google Chrome\.app\/Contents\/MacOS\/Google Chrome$/m.test(psOut)) runningBrowsers.push(['Google Chrome', makeChromiumScript('Google Chrome')]);
  if (/\/Arc\.app\/Contents\/MacOS\/Arc$/m.test(psOut)) runningBrowsers.push(['Arc', makeChromiumScript('Arc')]);
  if (/\/Brave Browser\.app\/Contents\/MacOS\/Brave Browser$/m.test(psOut)) runningBrowsers.push(['Brave Browser', makeChromiumScript('Brave Browser')]);
  if (/\/Safari\.app\/Contents\/MacOS\/Safari$/m.test(psOut)) runningBrowsers.push(['Safari', SAFARI_SCRIPT]);

  for (const [, script] of runningBrowsers) {
    const out = await runCmd('osascript', ['-e', script], 2500);
    if (out && out.includes('||')) {
      const [app, rawTitle] = out.split('||');
      const title = (rawTitle || app)
        .replace(/^Meet\s*[-–—]\s*/i, '')
        .replace(/\s*[-–—]\s*Google Chrome$/i, '')
        .trim();
      return { app: app.trim(), title: title || `${app.trim()} Call` };
    }
  }
  return null;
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
    const found = await detectActiveCall();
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
