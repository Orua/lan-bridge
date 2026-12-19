export {};

declare global {
  interface Window {
    electronAPI?: {
      setupDesktop: (signIn?: boolean) => Promise<import('./types').DesktopSetup>;
      getBridgeStatus: () => Promise<any>;
      exportConfig: () => Promise<{ yaml: string }>;
      importConfig: (yaml: string) => Promise<any>;
      selectFile: (options?: { filters?: Array<{ name: string; extensions: string[] }> }) => Promise<string | null>;
      saveFile: (options: { defaultPath?: string; content: string }) => Promise<string | null>;
      openExternal: (url: string) => Promise<void>;
      setLaunchAtLogin: (enabled: boolean) => Promise<{ status: string; enabled?: boolean; message?: string }>;
      restoreCodexOfficial: () => Promise<{ status: string; message: string; backup_path?: string }>;
      onBridgeStatus: (callback: (status: any) => void) => void;
      onBridgeLog: (callback: (log: any) => void) => void;
    };
  }
}
