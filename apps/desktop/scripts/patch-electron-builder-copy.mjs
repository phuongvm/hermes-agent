// builder-util's walk() drops .gitkeep/.DS_Store and copyDir() never makes empty dirs; the payload needs every entry.
import path from 'node:path'
import { createRequire, registerHooks } from 'node:module'
import { pathToFileURL } from 'node:url'

const require = createRequire(import.meta.url)
const appBuilderLib = require.resolve('app-builder-lib')
const builderUtil = createRequire(appBuilderLib).resolve('builder-util')
const fsUrl = pathToFileURL(path.join(path.dirname(builderUtil), 'fs.js')).href
const nsisToolsetUrl = pathToFileURL(path.join(path.dirname(appBuilderLib), 'toolsets', 'nsis.js')).href

const patches = [
  [
    `            if (name === ".DS_Store" || name === ".gitkeep") {
                return null;
            }
`,
    ''
  ],
  [
    `        consume: async (file, stat, parent) => {
            if (!stat.isFile() && !stat.isSymbolicLink()) {`,
    `        consume: async (file, stat, parent) => {
            if (stat.isDirectory()) {
                await mkdir(file.replace(src, destination), { recursive: true });
                return;
            }
            if (!stat.isFile() && !stat.isSymbolicLink()) {`
  ]
]

// cross-spawn >=7.1.0 escapes embedded double quotes as "" for .cmd batch files (GHSA-ghv9-86vm-4v8m),
// breaking makensis -XOutFile "..." arguments when invoked via makensis.cmd. Invoke windows/makensis.exe
// directly with NSISDIR set so argv bypasses cmd.exe entirely.
const nsisPatch = [
  `    const entrypointBundle = (bundlePath) => {
        // the entrypoint script auto-sets NSISDIR
        return { path: path.resolve(bundlePath, process.platform === "win32" ? "makensis.cmd" : "makensis") };
    };`,
  `    const entrypointBundle = (bundlePath) => {
        if (process.platform === "win32") {
            const nsisDir = path.resolve(bundlePath, "windows");
            return { path: path.resolve(nsisDir, "makensis.exe"), env: { NSISDIR: nsisDir } };
        }
        return { path: path.resolve(bundlePath, "makensis") };
    };`
]

// Transform builder-util & app-builder-lib in memory only; an upstream shape change must fail the build, not drop files again.
registerHooks({
  load(url, context, nextLoad) {
    const loaded = nextLoad(url, context)
    if (url === fsUrl) {
      let source = loaded.source.toString()
      for (const [needle, replacement] of patches) {
        if (!source.includes(needle)) {
          throw new Error('builder-util copy shape changed; revalidate patch-electron-builder-copy.mjs')
        }
        source = source.replace(needle, replacement)
      }
      return { ...loaded, source }
    }
    if (url === nsisToolsetUrl) {
      const source = loaded.source.toString()
      const [needle, replacement] = nsisPatch
      if (!source.includes(needle)) {
        throw new Error('app-builder-lib nsis toolset shape changed; revalidate patch-electron-builder-copy.mjs')
      }
      return { ...loaded, source: source.replace(needle, replacement) }
    }
    return loaded
  }
})
