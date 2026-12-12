// Embed an .ico into a Windows PE so Windows shows it as the app/taskbar icon.
// Usage: node set-icon.js <exe-path> <ico-path>
const fs = require('fs');
const ResEdit = require('resedit');
const [, , exePath, icoPath] = process.argv;
if (!exePath || !icoPath) { console.error('usage: set-icon.js <exe> <ico>'); process.exit(2); }
const exe = ResEdit.NtExecutable.from(fs.readFileSync(exePath));
const res = ResEdit.NtExecutableResource.from(exe);
const icon = ResEdit.Data.IconFile.from(fs.readFileSync(icoPath));
ResEdit.Resource.IconGroupEntry.replaceIconsForResource(
  res.entries, 1, 1033, icon.icons.map((i) => i.data)
);
res.outputResource(exe);
fs.writeFileSync(exePath, Buffer.from(exe.generate()));
console.log('icon embedded into', exePath);
