#!/usr/bin/env node
// Builds portable bundles dist/<platform>/ply-to-sog/{launcher, runtime/node, app/} plus an archive per platform.
// Usage: node scripts/build.mjs [--platform win32-x64|linux-x64|all] [--with-render-check] [--no-archive] [--node <path>]
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { cp, mkdir, readdir, readFile, rm, stat, writeFile } from 'node:fs/promises';
import { basename, dirname, join, relative, sep } from 'node:path';
import { fileURLToPath } from 'node:url';
import { writeTarGz } from './tar-gz.mjs';

const ROOT = join(dirname(fileURLToPath(import.meta.url)), '..');
const OUT = join(ROOT, 'dist');
const CACHE = join(OUT, '.cache');

const TARGETS = {
    'win32-x64': { goos: 'windows', goarch: 'amd64', launcher: 'ply-to-sog.exe', node: 'node.exe', archive: 'ply-to-sog-win-x64.zip' },
    'linux-x64': { goos: 'linux', goarch: 'amd64', launcher: 'ply-to-sog', node: 'node', archive: 'ply-to-sog-linux-x64.tar.gz' },
};

const args = process.argv.slice(2);
const flagValue = (name) => {
    const i = args.indexOf(name);
    return i >= 0 ? args[i + 1] : undefined;
};
const withRenderCheck = args.includes('--with-render-check');
const noArchive = args.includes('--no-archive');
const nodeOverride = flagValue('--node');
const platformArg = flagValue('--platform') ?? 'win32-x64';

// Packages that only serve the optional render check (PSNR comparison via sharp).
const RENDER_CHECK_ONLY = new Set(['sharp', '@img', 'detect-libc', 'semver']);
// Not needed at runtime: splat-transform's CLI bundles playcanvas; the rest is dev-only.
const ALWAYS_SKIP = new Set(['playcanvas', '@types', '.bin', '.yarn-integrity']);
// webgpu ships Dawn binaries for every platform; only the target's is kept.
const DAWN_PLATFORMS = new Set(['darwin-universal', 'linux-arm64', 'linux-x64', 'win32-arm64', 'win32-x64']);

function skipModule(src, platform) {
    const parts = relative(join(ROOT, 'node_modules'), src).split(sep);
    if (parts[0] === '') return false;
    if (ALWAYS_SKIP.has(parts[0])) return true;
    if (!withRenderCheck && RENDER_CHECK_ONLY.has(parts[0])) return true;
    if (parts[0] === 'webgpu' && parts[1] === 'dist' && DAWN_PLATFORMS.has(parts[2]) && parts[2] !== platform) return true;
    // Native sharp/libvips packages for other platforms (yarn only installs the host's).
    if (parts[0] === '@img' && /^sharp(-libvips)?-/.test(parts[1] ?? '') && !parts[1].endsWith(platform)) return true;
    const name = basename(src);
    if (name.endsWith('.map') || name.endsWith('.d.ts') || name.endsWith('.md')) return true;
    if (parts[0] === '@playcanvas' && name === 'index.cjs') return true;
    return false;
}

function run(cmd, cmdArgs, opts = {}) {
    const r = spawnSync(cmd, cmdArgs, { stdio: 'inherit', ...opts });
    if (r.status !== 0) throw new Error(`${cmd} ${cmdArgs.join(' ')} failed (${r.status ?? r.error})`);
}

const exists = (path) => stat(path).then(() => true, () => false);

/** Empties `dir`; a directory some process uses as its cwd cannot be removed on Windows, so it is kept (still emptied). */
async function resetDir(dir) {
    try {
        await rm(dir, { recursive: true, force: true });
    } catch (err) {
        if (err.code !== 'EBUSY' && err.code !== 'EPERM') throw err;
        for (const entry of await readdir(dir, { withFileTypes: true })) {
            const path = join(dir, entry.name);
            if (entry.isDirectory()) await resetDir(path);
            else await rm(path, { force: true });
        }
    }
}

/** Official Node release for `platform` matching the running Node version, checked against nodejs.org's SHASUMS256. */
async function downloadNode(platform) {
    const base = `https://nodejs.org/dist/${process.version}`;
    const file = `node-${process.version}-${platform}.tar.gz`;
    const fetchOk = async (url) => {
        const res = await fetch(url);
        if (!res.ok) throw new Error(`GET ${url} -> ${res.status}`);
        return Buffer.from(await res.arrayBuffer());
    };
    console.log(`downloading ${base}/${file}`);
    const [archive, sums] = await Promise.all([fetchOk(`${base}/${file}`), fetchOk(`${base}/SHASUMS256.txt`)]);
    const expected = sums.toString().split('\n').find((l) => l.endsWith(` ${file}`))?.split(/\s+/)[0];
    const actual = createHash('sha256').update(archive).digest('hex');
    if (!expected || expected !== actual) throw new Error(`SHA256 mismatch for ${file}`);

    await mkdir(CACHE, { recursive: true });
    const archivePath = join(CACHE, file);
    await writeFile(archivePath, archive);
    // Explicit path: a GNU tar earlier on PATH (git-bash) reads "E:" as a remote host.
    run(sysTar(), ['-x', '-f', archivePath, '-C', CACHE, `node-${process.version}-${platform}/bin/node`]);
    await rm(archivePath);
    return join(CACHE, `node-${process.version}-${platform}`, 'bin', 'node');
}

const sysTar = () => (process.platform === 'win32' ? join(process.env.SystemRoot ?? 'C:\\Windows', 'System32', 'tar.exe') : 'tar');

async function nodeFor(platform) {
    if (nodeOverride) return nodeOverride;
    if (platform === `${process.platform}-${process.arch}`) return process.execPath;
    const cached = join(CACHE, `node-${process.version}-${platform}`, 'bin', 'node');
    return (await exists(cached)) ? cached : downloadNode(platform);
}

async function build(platform) {
    const target = TARGETS[platform];
    const bundleParent = join(OUT, platform);
    const bundle = join(bundleParent, 'ply-to-sog');

    if (!(await exists(join(ROOT, 'node_modules', 'webgpu', 'dist', platform)))) throw new Error('Run yarn install first');
    if (withRenderCheck && !(await exists(join(ROOT, 'node_modules', '@img', `sharp-${platform}`)))) {
        throw new Error(`--with-render-check needs @img/sharp-${platform} in node_modules (yarn install on that platform, or add it manually)`);
    }
    const nodeSrc = await nodeFor(platform);
    if (!(await exists(nodeSrc))) throw new Error(`node binary not found: ${nodeSrc}`);

    await resetDir(bundleParent);
    await mkdir(join(bundle, 'runtime'), { recursive: true });
    await mkdir(join(bundle, 'app'), { recursive: true });

    await cp(nodeSrc, join(bundle, 'runtime', target.node));
    await cp(join(ROOT, 'ply-to-sog.mjs'), join(bundle, 'app', 'ply-to-sog.mjs'));
    await cp(join(ROOT, 'zip-dir.mjs'), join(bundle, 'app', 'zip-dir.mjs'));
    await cp(join(ROOT, 'package.json'), join(bundle, 'app', 'package.json'));
    await cp(join(ROOT, 'README.md'), join(bundle, 'README.md'));
    await cp(join(ROOT, 'auto-convert.sh'), join(bundle, 'auto-convert.sh'));
    await cp(join(ROOT, 'node_modules'), join(bundle, 'app', 'node_modules'), {
        recursive: true,
        filter: (src) => !skipModule(src, platform),
    });

    run('go', ['build', '-trimpath', '-ldflags', '-s -w', '-o', join(bundle, target.launcher), '.'], {
        cwd: join(ROOT, 'launcher'),
        env: { ...process.env, GOOS: target.goos, GOARCH: target.goarch, CGO_ENABLED: '0' },
    });

    if (!noArchive) {
        const archive = join(OUT, target.archive);
        await rm(archive, { force: true });
        if (target.archive.endsWith('.zip')) {
            run(sysTar(), ['-a', '-c', '-f', archive, '-C', bundleParent, 'ply-to-sog']);
        } else {
            // Dawn's .node files are dlopen'ed and need no exec bit; only the executables and the entry script do.
            const executables = new Set([target.launcher, `runtime/${target.node}`, 'auto-convert.sh']);
            await writeTarGz(archive, bundle, 'ply-to-sog', (rel) => executables.has(rel));
        }
        console.log(`archive: ${archive}`);
    }
    console.log(`bundle: ${bundle}`);
}

async function main() {
    const platforms = platformArg === 'all' ? Object.keys(TARGETS) : [platformArg];
    for (const p of platforms) {
        if (!TARGETS[p]) throw new Error(`Unknown platform ${p} (use ${Object.keys(TARGETS).join(', ')} or all)`);
    }
    if (nodeOverride && platforms.length > 1) throw new Error('--node applies to a single --platform');
    for (const p of platforms) await build(p);
}

main().catch((e) => {
    console.error(e.message);
    process.exit(1);
});
