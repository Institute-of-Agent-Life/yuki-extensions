// The status DTO the admin plugin's Python server returns from api/status.
export interface PluginStatus {
  id: string;
  online: boolean;
}

export interface AdminStatus {
  version: string;
  plugins: PluginStatus[];
}

export function describe(status: AdminStatus): string {
  const online = status.plugins.filter((plugin) => plugin.online).length;
  return `Yuki ${status.version}: ${online} of ${status.plugins.length} plugins online`;
}
