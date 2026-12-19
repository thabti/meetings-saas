/**
 * Privacy-first validated macOS meeting detector.
 *
 * Only triggers when a REAL meeting is validated — never on general mic usage
 * (e.g., Siri, dictation, Voice Memos):
 *   1. Confirmed call app (Zoom CptHost, FaceTime, Webex) or active meeting browser tab
 *      (Google Meet, Microsoft Teams, Zoom web, Slack Huddle), optionally corroborated
 *      with active mic state; OR
 *   2. Active microphone stream AND a scheduled Google Calendar meeting happening right now.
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

async function isMicActive() {
  if (process.platform !== 'darwin') return false;
  // CoreAudio IOAudioEngineState = 1 indicates an active audio input/output engine
  const out = await runCmd('sh', ['-c', "ioreg -r -c AppleHDAEngineInput -c IOAudioEngine 2>/dev/null | grep -E 'IOAudioEngineState.*= 1' | head -n 1"], 1800);
  if (out) return true;
  // Fallback for Apple Silicon (AppleMCA2 / VirtualAudio): check if coreaudiod has active mic client
  const out2 = await runCmd('sh', ['-c', "pmset -g assertions 2>/dev/null | grep -iE 'coreaudiod.*audio|PreventUserIdleSystemSleep.*audio' | head -n 1"], 1800);
  return Boolean(out2);
}

function findCurrentCalendarEvent(events) {
  if (!Array.isArray(events) || !events.length) return null;
  const now = new Date();
  const today = `${now.getFullYear()}-${String(now.getMonth() + 1).padStart(2, '0')}-${String(now.getDate()).padStart(2, '0')}`;
  const nowMin = now.getHours() * 60 + now.getMinutes();
  for (const e of events) {
    if (!e || e.all_day || e.date !== today || !e.start) continue;
    const [sh, sm] = String(e.start).split(':').map(Number);
    const sMin = sh * 60 + sm;
    let eMin = sMin + 45;
    if (e.end) {
      const [eh, em] = String(e.end).split(':').map(Number);
      eMin = eh * 60 + em;
    }
    // Validated window: 5 min before start until scheduled end
    if (nowMin >= sMin - 5 && nowMin <= eMin) return e;
  }
  return null;
}

async function detectActiveCall(getCalendarEvents) {
  if (process.platform !== 'darwin') return null;
  const psOut = await runCmd('ps', ['-eo', 'comm']);
  if (!psOut) return null;

  const calEv = findCurrentCalendarEvent(getCalendarEvents ? getCalendarEvents() : []);
  const micOn = await isMicActive();

  // 1. Confirmed native meeting apps (never general mic usage)
  if (/\/CptHost$/m.test(psOut)) {
    return { app: 'Zoom', title: calEv ? calEv.title : 'Zoom Meeting', micActive: micOn, event: calEv };
  }
  if (/\/FaceTime$/m.test(psOut) && /avconferenced/m.test(psOut)) {
    return { app: 'FaceTime', title: calEv ? calEv.title : 'FaceTime Call', micActive: micOn, event: calEv };
  }
  if (/\/Cisco Webex Meetings/m.test(psOut)) {
    return { app: 'Webex', title: calEv ? calEv.title : 'Webex Meeting', micActive: micOn, event: calEv };
  }

  // 2. Active meeting tab in a browser confirmed running via `ps`
  const runningBrowsers = [];
  if (/\/Google Chrome\.app\/Contents\/MacOS\/Google Chrome$/m.test(psOut)) runningBrowsers.push(['Google Chrome', makeChromiumScript('Google Chrome')]);
  if (/\/Arc\.app\/Contents\/MacOS\/Arc$/m.test(psOut)) runningBrowsers.push(['Arc', makeChromiumScript('Arc')]);
  if (/\/Brave Browser\.app\/Contents\/MacOS\/Brave Browser$/m.test(psOut)) runningBrowsers.push(['Brave Browser', makeChromiumScript('Brave Browser')]);
  if (/\/Safari\.app\/Contents\/MacOS\/Safari$/m.test(psOut)) runningBrowsers.push(['Safari', SAFARI_SCRIPT]);

  for (const [, script] of runningBrowsers) {
    const out = await runCmd('osascript', ['-e', script], 2500);
    if (out && out.includes('||')) {
      const [app, rawTitle] = out.split('||');
      const cleaned = (rawTitle || '')
        .replace(/^Meet\s*[-–—]\s*/i, '')
        .replace(/\s*[-–—]\s*Google Chrome$/i, '')
        .trim();
      const title = (calEv && calEv.title) || cleaned || `${app.trim()} Call`;
      return { app: app.trim(), title, micActive: micOn, event: calEv };
    }
  }

  // 3. Validated mic usage: ONLY trigger when mic is active AND a calendar meeting is scheduled right now!
  if (micOn && calEv) {
    return { app: 'Calendar + Mic', title: calEv.title, micActive: true, event: calEv };
  }

  return null;
}

class MeetingDetector {
  constructor({ onStart, onStop, onTick, getCalendarEvents } = {}) {
    this.onStart = onStart || (() => {});
    this.onStop = onStop || (() => {});
    this.onTick = onTick || (() => {});
    this.getCalendarEvents = getCalendarEvents || (() => []);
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
    const found = await detectActiveCall(this.getCalendarEvents);
    if (found) {
      this.misses = 0;
      this.hits++;
      if (!this.active && this.hits >= 2) {
        this.active = { ...found, startedAt: new Date().toISOString() };
        this.onStart(this.active);
      } else if (this.active) {
        this.active.micActive = found.micActive;
        if (found.title && found.title !== this.active.title) this.active.title = found.title;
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
