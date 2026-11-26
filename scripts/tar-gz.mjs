// Minimal ustar writer so Linux archives get correct exec bits even when built on Windows.
import { createWriteStream } from 'node:fs';
import { readdir, readFile } from 'node:fs/promises';
import { join } from 'node:path';
import { createGzip } from 'node:zlib';

const BLOCK = 512;

function field(buf, offset, length, value) {
    buf.write(value, offset, length, 'utf8');
}

function octal(buf, offset, length, value) {
    field(buf, offset, length, `${value.toString(8).padStart(length - 1, '0')}\0`);
}

function splitName(name) {
    if (Buffer.byteLength(name) <= 100) return { name, prefix: '' };
    for (let i = name.indexOf('/'); i >= 0; i = name.indexOf('/', i + 1)) {
        const prefix = name.slice(0, i);
        const rest = name.slice(i + 1);
        if (Buffer.byteLength(prefix) <= 155 && Buffer.byteLength(rest) <= 100) return { name: rest, prefix };
    }
    throw new Error(`Path too long for ustar: ${name}`);
}

function header(path, { size, mode, isDir, mtime }) {
    const buf = Buffer.alloc(BLOCK);
    const { name, prefix } = splitName(isDir ? `${path}/` : path);
    field(buf, 0, 100, name);
    octal(buf, 100, 8, mode);
    octal(buf, 108, 8, 0);
    octal(buf, 116, 8, 0);
    octal(buf, 124, 12, size);
    octal(buf, 136, 12, mtime);
    buf.fill(0x20, 148, 156);
    buf[156] = (isDir ? '5' : '0').charCodeAt(0);
    field(buf, 257, 6, 'ustar\0');
    field(buf, 263, 2, '00');
    field(buf, 345, 155, prefix);
    let sum = 0;
    for (const b of buf) sum += b;
    field(buf, 148, 8, `${sum.toString(8).padStart(6, '0')}\0 `);
    return buf;
}

/**
 * Writes `rootDir` into `outFile` as `<topName>/...`.
 * `isExecutable(relPath)` picks 0755 over 0644 for files; relPath is relative to rootDir with `/` separators.
 */
export async function writeTarGz(outFile, rootDir, topName, isExecutable) {
    const gzip = createGzip({ level: 9 });
    const sink = createWriteStream(outFile);
    const finished = new Promise((resolve, reject) => {
        sink.on('finish', resolve);
        sink.on('error', reject);
        gzip.on('error', reject);
    });
    gzip.pipe(sink);

    const write = (chunk) => new Promise((resolve) => {
        if (gzip.write(chunk)) resolve();
        else gzip.once('drain', resolve);
    });
    const mtime = Math.floor(Date.now() / 1000);

    async function walk(dir, rel) {
        const entries = (await readdir(dir, { withFileTypes: true })).sort((a, b) => (a.name < b.name ? -1 : 1));
        for (const entry of entries) {
            const childRel = rel ? `${rel}/${entry.name}` : entry.name;
            const full = join(dir, entry.name);
            const path = `${topName}/${childRel}`;
            if (entry.isDirectory()) {
                await write(header(path, { size: 0, mode: 0o755, isDir: true, mtime }));
                await walk(full, childRel);
            } else if (entry.isFile()) {
                const data = await readFile(full);
                await write(header(path, { size: data.length, mode: isExecutable(childRel) ? 0o755 : 0o644, isDir: false, mtime }));
                await write(data);
                const pad = (BLOCK - (data.length % BLOCK)) % BLOCK;
                if (pad) await write(Buffer.alloc(pad));
            } else {
                throw new Error(`Unsupported entry (symlink?): ${full}`);
            }
        }
    }

    await write(header(topName, { size: 0, mode: 0o755, isDir: true, mtime }));
    await walk(rootDir, '');
    await write(Buffer.alloc(BLOCK * 2));
    gzip.end();
    await finished;
}
