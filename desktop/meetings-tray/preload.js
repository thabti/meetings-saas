const { contextBridge, ipcRenderer } = require('electron');

contextBridge.exposeInMainWorld('meetingsTray', {
  getState: () => ipcRenderer.invoke('get-state'),
  saveConfig: (cfg) => ipcRenderer.invoke('save-config', cfg),
  loginWithGoogle: (serverUrl) => ipcRenderer.invoke('login-google', serverUrl),
  signOut: () => ipcRenderer.invoke('sign-out'),
  pickPath: (opts) => ipcRenderer.invoke('pick-path', opts),
  syncNow: () => ipcRenderer.invoke('sync-now'),
  openDashboard: () => ipcRenderer.invoke('open-dashboard'),
  onUpdate: (cb) => ipcRenderer.on('status-update', (_e, data) => cb(data)),
});
