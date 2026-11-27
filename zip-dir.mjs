#!/usr/bin/env node
// Packs a directory into an uncompressed ZIP (used for .sog: WebP data is already compressed).
// Usage: node zip-dir.mjs <dir> <out.zip>
import { createReadStream } from 'node:fs';
import { open, readdir, rename, rm, stat } from 'node:fs/promises';
import { join, relative, resolve, sep } from 'node:path';
import { crc32 } from 'node:zlib';

const U16 = 0xffff;
const U32 = 0xffffffff;

async function listFiles(root) {
    const files = [];
    const walk = async (dir) => {
        const entries = await readdir(dir, { withFileTypes: true });
        entries.sort((a, b) => (a.name < b.name ? -1 : 1));
        for (const entry of entries) {
            const full = join(dir, entry.name);
            if (entry.isDirectory()) await walk(full);
            else if (entry.isFile()) files.push(full);
        }
    };
    await walk(root);
    return files;
}

async function crcOf(path) {
    let crc = 0;
    for await (const chunk of createReadStream(path, { highWaterMark: 4 << 20 })) crc = crc32(chunk, crc);
    return crc;
}

function dosDateTime(d) {
    const year = Math.max(d.getFullYear(), 1980);
    return {
        time: (d.getHours() << 11) | (d.getMinutes() << 5) | (d.getSeconds() >> 1),
        date: ((year - 1980) << 9) | ((d.getMonth() + 1) << 5) | d.getDate(),
    };
}

function zip64Extra(values) {
    const buf = Buffer.alloc(4 + values.length * 8);
    buf.writeUInt16LE(0x0001, 0);
    buf.writeUInt16LE(values.length * 8, 2);
    values.forEach((v, i) => buf.writeBigUInt64LE(BigInt(v), 4 + i * 8));
    return buf;
}

function localHeader(name, size, crc, dt) {
    const big = size >= U32;
    const extra = big ? zip64Extra([size, size]) : Buffer.alloc(0);
    const h = Buffer.alloc(30);
    h.writeUInt32LE(0x04034b50, 0);
    h.writeUInt16LE(big ? 45 : 20, 4);
    h.writeUInt16LE(0x0800, 6); // UTF-8 names
    h.writeUInt16LE(0, 8); // stored
    h.writeUInt16LE(dt.time, 10);
    h.writeUInt16LE(dt.date, 12);
    h.writeUInt32LE(crc, 14);
    h.writeUInt32LE(big ? U32 : size, 18);
    h.writeUInt32LE(big ? U32 : size, 22);
    h.writeUInt16LE(name.length, 26);
    h.writeUInt16LE(extra.length, 28);
    return Buffer.concat([h, name, extra]);
}

function centralHeader(name, size, crc, dt, offset) {
    const bigSize = size >= U32;
    const bigOffset = offset >= U32;
    const fields = [];
    if (bigSize) fields.push(size, size);
    if (bigOffset) fields.push(offset);
    const extra = fields.length ? zip64Extra(fields) : Buffer.alloc(0);
    const h = Buffer.alloc(46);
    h.writeUInt32LE(0x02014b50, 0);
    h.writeUInt16LE(45, 4);
    h.writeUInt16LE(fields.length ? 45 : 20, 6);
    h.writeUInt16LE(0x0800, 8);
    h.writeUInt16LE(0, 10);
    h.writeUInt16LE(dt.time, 12);
    h.writeUInt16LE(dt.date, 14);
    h.writeUInt32LE(crc, 16);
    h.writeUInt32LE(bigSize ? U32 : size, 20);
    h.writeUInt32LE(bigSize ? U32 : size, 24);
    h.writeUInt16LE(name.length, 28);
    h.writeUInt16LE(extra.length, 30);
    h.writeUInt32LE(bigOffset ? U32 : offset, 42);
    return Buffer.concat([h, name, extra]);
}

function endRecords(count, cdSize, cdOffset, endOffset) {
    const parts = [];
    if (count >= U16 || cdSize >= U32 || cdOffset >= U32) {
        const z = Buffer.alloc(56);
        z.writeUInt32LE(0x06064b50, 0);
        z.writeBigUInt64LE(44n, 4);
        z.writeUInt16LE(45, 12);
        z.writeUInt16LE(45, 14);
        z.writeBigUInt64LE(BigInt(count), 24);
        z.writeBigUInt64LE(BigInt(count), 32);
        z.writeBigUInt64LE(BigInt(cdSize), 40);
        z.writeBigUInt64LE(BigInt(cdOffset), 48);
        const loc = Buffer.alloc(20);
        loc.writeUInt32LE(0x07064b50, 0);
        loc.writeBigUInt64LE(BigInt(endOffset), 8);
        loc.writeUInt32LE(1, 16);
        parts.push(z, loc);
    }
    const e = Buffer.alloc(22);
    e.writeUInt32LE(0x06054b50, 0);
    e.writeUInt16LE(Math.min(count, U16), 8);
    e.writeUInt16LE(Math.min(count, U16), 10);
    e.writeUInt32LE(Math.min(cdSize, U32), 12);
    e.writeUInt32LE(Math.min(cdOffset, U32), 16);
    parts.push(e);
    return Buffer.concat(parts);
}

async function zipDir(srcArg, destArg) {
    const src = resolve(srcArg);
    const dest = resolve(destArg);
    if (!(await stat(src)).isDirectory()) throw new Error(`${src} is not a directory`);
    const tmp = `${dest}.tmp`;
    const files = (await listFiles(src)).filter((f) => f !== tmp && f !== dest);
    if (files.length === 0) throw new Error(`${src} has no files`);

    const out = await open(tmp, 'w');
    let offset = 0;
    const write = async (buf) => {
        await out.writeFile(buf);
        offset += buf.length;
    };
    try {
        const central = [];
        for (const file of files) {
            const st = await stat(file);
            const name = Buffer.from(relative(src, file).split(sep).join('/'), 'utf8');
            const crc = await crcOf(file);
            const dt = dosDateTime(st.mtime);
            const start = offset;
            await write(localHeader(name, st.size, crc, dt));
            let written = 0;
            for await (const chunk of createReadStream(file, { highWaterMark: 4 << 20 })) {
                await write(chunk);
                written += chunk.length;
            }
            if (written !== st.size) throw new Error(`${file} changed while packing`);
            central.push(centralHeader(name, st.size, crc, dt, start));
        }
        const cdOffset = offset;
        for (const record of central) await write(record);
        const cdSize = offset - cdOffset;
        await write(endRecords(central.length, cdSize, cdOffset, offset));
    } catch (err) {
        await out.close();
        await rm(tmp, { force: true });
        throw err;
    }
    await out.close();
    if ((await stat(tmp)).size !== offset) {
        await rm(tmp, { force: true });
        throw new Error('written size mismatch');
    }
    await rename(tmp, dest);
    return { count: files.length, bytes: offset };
}

const [src, dest] = process.argv.slice(2);
if (!src || !dest) {
    process.stderr.write('Usage: node zip-dir.mjs <dir> <out.zip>\n');
    process.exit(2);
}
zipDir(src, dest).then(
    ({ count, bytes }) => process.stdout.write(`   packed ${count} file(s), ${(bytes / 1048576).toFixed(1)} MB -> ${dest}\n`),
    (err) => {
        process.stderr.write(`zip-dir: ${err.message}\n`);
        process.exit(1);
    },
);
