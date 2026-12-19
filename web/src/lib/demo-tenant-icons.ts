import { iconFileError, type TenantIcons } from './tenant-icons.ts';

export function demoTenantIcons(inUse: (id: string) => boolean): TenantIcons {
  const files = new Map<string, { name: string; file: File }>();
  const limits = { max_icons: 100, max_upload_bytes: 1048576 };
  function get(id: string) {
    const item = files.get(id);
    if (!item) throw Error('This icon is no longer available.');
    return item;
  }
  return {
    async list() {
      return { ...limits, can_manage: true, icons: Array.from(files, ([id, { name }]) => ({ id, name })) };
    },
    async image(id) { return get(id).file; },
    async upload(name, file) {
      const invalid = iconFileError(file, limits.max_upload_bytes);
      if (invalid) throw Error(invalid);
      if (files.size >= limits.max_icons) throw Error('The icon library is full.');
      const id = crypto.randomUUID();
      files.set(id, { name, file });
      return { id, name };
    },
    async rename(id, name) {
      get(id).name = name;
      return { id, name };
    },
    async remove(id) {
      if (inUse(id)) throw Error('This icon is still in use.');
      files.delete(id);
    },
  };
}
