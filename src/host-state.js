export const ALL_HOST_KEY = "all";

const HOST_KEY_PATTERN = /^[A-Za-z0-9][A-Za-z0-9._:-]{0,119}$/;

export function normalizeHost(value, hosts = null) {
  const host = String(value || ALL_HOST_KEY);
  if (host === ALL_HOST_KEY || !HOST_KEY_PATTERN.test(host)) return ALL_HOST_KEY;
  if (Array.isArray(hosts) && !hosts.some((item) => String(item.host_key) === host)) {
    return ALL_HOST_KEY;
  }
  return host;
}

export function hostOptions(hosts = []) {
  const options = hosts
    .filter((host) => host && host.host_key && host.host_key !== ALL_HOST_KEY)
    .map((host) => ({
      value: String(host.host_key),
      label: String(host.label || host.display_name || host.host_key)
    }))
    .sort((left, right) => {
      if (left.value === "local") return -1;
      if (right.value === "local") return 1;
      return left.label.localeCompare(right.label) || left.value.localeCompare(right.value);
    });
  return [{ value: ALL_HOST_KEY, label: "ALL HOSTS" }, ...options];
}
