const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('meetingsTray', {
  getState: () => ipcRenderer.invoke('get-state'),
  saveConfig: (cfg) => ipcRenderer.invoke('save-config', cfg),
  loginWithGoogle: (serverUrl) => ipcRenderer.invoke('login-google', serverUrl),
  signOut: () => ipcRenderer.invoke('sign-out'),
  pickPath: (opts) => ipcRenderer.invoke('pick-path', opts),
  syncNow: () => ipcRenderer.invoke('sync-now'),
  refreshCalendar: () => ipcRenderer.invoke('refresh-calendar'),
  openDashboard: () => ipcRenderer.invoke('open-dashboard'),
  openUrl: (url) => ipcRenderer.invoke('open-url', url),
  openMeetingsFolder: () => ipcRenderer.invoke('open-meetings-folder'),
  openLocalFile: (filePath) => ipcRenderer.invoke('open-local-file', filePath),

  // Local Whisper model manager
  getModels: () => ipcRenderer.invoke('get-models'),
  installWhisper: () => ipcRenderer.invoke('install-whisper'),
  downloadModel: (modelId) => ipcRenderer.invoke('download-model', modelId),
  selectModel: (modelId) => ipcRenderer.invoke('select-model', modelId),
  deleteModel: (modelId) => ipcRenderer.invoke('delete-model', modelId),

  // Privacy-first local audio recording & transcription
  recStart: (title) => ipcRenderer.invoke('rec-start', title),
  recChunk: (pcm16Buffer) => ipcRenderer.send('rec-chunk', pcm16Buffer),
  recFinish: (title) => ipcRenderer.invoke('rec-finish', title),

  onUpdate: (cb) => ipcRenderer.on('status-update', (_e, data) => cb(data)),
  onModelProgress: (cb) => ipcRenderer.on('model-progress', (_e, data) => cb(data)),
  onAutoRecCmd: (cb) => ipcRenderer.on('auto-rec-cmd', (_e, data) => cb(data)),
});
