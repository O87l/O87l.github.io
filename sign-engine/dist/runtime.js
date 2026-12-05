import JSZip from "jszip";
const MODULE_URL = new URL(import.meta.url);
const WASM_BUNDLE_URL = new URL("../binary/zsign-wasm.min.js", MODULE_URL);
const IS_NODE = MODULE_URL.protocol === "file:";
let wasmBundlePromise = null;
function toUint8Array(value, name) {
    if (value instanceof Uint8Array) {
        return value;
    }
    if (typeof Buffer !== "undefined" && Buffer.isBuffer(value)) {
        const bufferValue = value;
        return new Uint8Array(bufferValue.buffer, bufferValue.byteOffset, bufferValue.byteLength);
    }
    if (value instanceof ArrayBuffer) {
        return new Uint8Array(value);
    }
    throw new TypeError(`${name} must be Uint8Array, Buffer, or ArrayBuffer.`);
}
function normalizePath(pathname) {
    return String(pathname || "").replace(/\\/g, "/").replace(/^\/+/, "");
}
function resolveBundleExports(input) {
    if (input && typeof input === "object" && "default" in input) {
        const nested = resolveBundleExports(input.default);
        if (nested) {
            return nested;
        }
    }
    if (!input || typeof input !== "object") {
        return null;
    }
    const candidate = input;
    if (candidate.ZsignWasmClient && typeof candidate.ZsignWasmClient.create === "function") {
        return candidate;
    }
    return null;
}
/**
 * Emscripten still emits a CommonJS-flavored bundle here, so the browser path
 * keeps the runtime lazy by evaluating the generated file only when needed.
 */
async function loadBrowserBundle() {
    try {
        const imported = await import(/* @vite-ignore */ WASM_BUNDLE_URL.href);
        const resolved = resolveBundleExports(imported);
        if (resolved) {
            return resolved;
        }
    }
    catch {
    }
    const response = await fetch(WASM_BUNDLE_URL.href);
    if (!response.ok) {
        throw new Error(`Failed to fetch wasm bundle: ${response.status} ${response.statusText}`);
    }
    const source = await response.text();
    const cjsModule = { exports: {} };
    const evaluate = new Function("module", "exports", "require", "__filename", "__dirname", "globalThis", source);
    evaluate(cjsModule, cjsModule.exports, undefined, WASM_BUNDLE_URL.pathname, "", globalThis);
    const resolved = resolveBundleExports(cjsModule.exports);
    if (!resolved) {
        throw new Error("Invalid wasm bundle exports.");
    }
    return resolved;
}
async function loadNodeBundle() {
    const [{ createRequire }, { fileURLToPath }] = await Promise.all([
        import("node:module"),
        import("node:url"),
    ]);
    const require = createRequire(import.meta.url);
    const loaded = require(fileURLToPath(WASM_BUNDLE_URL));
    const resolved = resolveBundleExports(loaded);
    if (!resolved) {
        throw new Error("Invalid wasm bundle exports.");
    }
    return resolved;
}
async function getWasmBundle() {
    if (!wasmBundlePromise) {
        wasmBundlePromise = IS_NODE ? loadNodeBundle() : loadBrowserBundle();
    }
    return await wasmBundlePromise;
}
export async function createZsignModule(opts = {}) {
    const bundle = await getWasmBundle();
    const factory = bundle.createZsignModule || bundle.createEmbeddedZsignModule;
    if (typeof factory !== "function") {
        throw new Error("Cannot resolve wasm module factory.");
    }
    return factory(opts);
}
export async function createEmbeddedZsignModule(opts = {}) {
    const bundle = await getWasmBundle();
    const factory = bundle.createEmbeddedZsignModule || bundle.createZsignModule;
    if (typeof factory !== "function") {
        throw new Error("Cannot resolve embedded wasm module factory.");
    }
    return factory(opts);
}
export class ZsignWasmClient {
    mod;
    client;
    constructor(client) {
        this.client = client;
        this.mod = client.mod;
    }
    static async create(options = {}) {
        const bundle = await getWasmBundle();
        const client = await bundle.ZsignWasmClient.create(options);
        return new ZsignWasmClient(client);
    }
    version() {
        return this.client.version();
    }
    setLogLevel(level) {
        return this.client.setLogLevel(level);
    }
    signMachO(inputMachO, options = {}) {
        return this.client.signMacho(inputMachO, options);
    }
    signBundle(inputFolder, options = {}) {
        return this.client.signBundle(inputFolder, options);
    }
    signBundleMulti(inputFolder, options) {
        return this.client.signBundleMulti(inputFolder, options);
    }
}
export class ZsignWasmResigner {
    mod;
    client;
    fs;
    constructor(client) {
        this.client = client;
        this.mod = client.mod;
        if (!client.mod.FS) {
            throw new Error("Emscripten FS is not available.");
        }
        this.fs = client.mod.FS;
    }
    static async create(options = {}) {
        let moduleFactory = options.moduleFactory;
        if (!moduleFactory) {
            const bundle = await getWasmBundle();
            moduleFactory = bundle.createEmbeddedZsignModule || bundle.createZsignModule;
        }
        if (typeof moduleFactory !== "function") {
            throw new Error("Cannot resolve wasm module factory.");
        }
        const client = await ZsignWasmClient.create({
            moduleFactory,
            moduleOptions: options.moduleOptions || {},
        });
        return new ZsignWasmResigner(client);
    }
    version() {
        return this.client.version();
    }
    setLogLevel(level) {
        return this.client.setLogLevel(level);
    }
    signMachO(inputMachO, options = {}) {
        return this.client.signMachO(inputMachO, options);
    }
    async signIpa(inputIpa, options = {}) {
        const ipaBytes = toUint8Array(inputIpa, "inputIpa");
        const inputZip = await JSZip.loadAsync(ipaBytes);
        const workspace = this.newWorkspacePath();
        const inputRoot = `${workspace}/input`;
        const assetRoot = `${workspace}/assets`;
        this.fs.mkdirTree(inputRoot);
        this.fs.mkdirTree(assetRoot);
        try {
            for (const [entryName, entry] of Object.entries(inputZip.files)) {
                const cleanName = normalizePath(entryName);
                if (!cleanName) {
                    continue;
                }
                const outputPath = `${inputRoot}/${cleanName}`;
                if (entry.dir) {
                    this.fs.mkdirTree(outputPath);
                    continue;
                }
                const data = await entry.async("uint8array");
                this.writeFile(outputPath, data);
            }
            const certFile = this.writeOptionalAsset(assetRoot, "cert.bin", options.cert);
            const pkeyFile = this.writeOptionalAsset(assetRoot, "pkey.bin", options.pkey);
            const provFile = this.writeOptionalAsset(assetRoot, "prov.mobileprovision", options.prov);
            const entitlementsFile = this.writeOptionalAsset(assetRoot, "entitlements.plist", options.entitlements);
            this.client.signBundle(inputRoot, {
                certFile,
                pkeyFile,
                provFile,
                password: typeof options.password === "string" ? options.password : "",
                entitlementsFile,
                bundleId: typeof options.bundleId === "string" ? options.bundleId : "",
                bundleVersion: typeof options.bundleVersion === "string" ? options.bundleVersion : "",
                displayName: typeof options.displayName === "string" ? options.displayName : "",
                adhoc: !!options.adhoc,
                sha256Only: !!options.sha256Only,
                forceSign: options.forceSign !== undefined ? !!options.forceSign : true,
                weakInject: !!options.weakInject,
                enableCache: !!options.enableCache,
            });
            const outputZip = new JSZip();
            this.walkFiles(inputRoot, (absolutePath) => {
                const relativePath = absolutePath.slice(inputRoot.length + 1);
                outputZip.file(relativePath, this.fs.readFile(absolutePath, { encoding: "binary" }));
            });
            return await outputZip.generateAsync({
                type: "uint8array",
                compression: "DEFLATE",
                compressionOptions: {
                    level: Number.isInteger(options.zipLevel) ? options.zipLevel : 9,
                },
            });
        }
        finally {
            this.removeRecursively(workspace);
        }
    }
    writeOptionalAsset(assetRoot, filename, data) {
        if (data == null) {
            return "";
        }
        const bytes = toUint8Array(data, filename);
        const outputPath = `${assetRoot}/${filename}`;
        this.writeFile(outputPath, bytes);
        return outputPath;
    }
    writeFile(outputPath, data) {
        const separatorIndex = outputPath.lastIndexOf("/");
        if (separatorIndex > 0) {
            this.fs.mkdirTree(outputPath.slice(0, separatorIndex));
        }
        this.fs.writeFile(outputPath, data, { canOwn: true });
    }
    walkFiles(rootPath, onFile) {
        for (const name of this.fs.readdir(rootPath)) {
            if (name === "." || name === "..") {
                continue;
            }
            const absolutePath = `${rootPath}/${name}`;
            const stat = this.fs.stat(absolutePath);
            if (this.fs.isDir(stat.mode)) {
                this.walkFiles(absolutePath, onFile);
            }
            else if (this.fs.isFile(stat.mode)) {
                onFile(absolutePath);
            }
        }
    }
    removeRecursively(pathname) {
        const info = this.fs.analyzePath(pathname);
        if (!info.exists) {
            return;
        }
        const stat = this.fs.stat(pathname);
        if (this.fs.isDir(stat.mode)) {
            for (const name of this.fs.readdir(pathname)) {
                if (name === "." || name === "..") {
                    continue;
                }
                this.removeRecursively(`${pathname}/${name}`);
            }
            this.fs.rmdir(pathname);
            return;
        }
        this.fs.unlink(pathname);
    }
    newWorkspacePath() {
        const workspace = `/zsign_ws_${Date.now()}_${Math.floor(Math.random() * 1e9)}`;
        this.fs.mkdirTree(workspace);
        return workspace;
    }
}
