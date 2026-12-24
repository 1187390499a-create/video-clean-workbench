import {copyFile, mkdir, readFile, writeFile, cp} from "node:fs/promises";
import {createHash} from "node:crypto";
import {resolve} from "node:path";

const output = resolve(process.argv[2] || "dist");
const subdir = name => resolve(output, name);
const pythonFiles = ["container.py", "hidden.py", "perceptual.py"];
const version = createHash("sha256");
for (const source of ["web/app.js", "browser/backend.js", "browser/engine.js", "browser/python-worker.js",
  ...pythonFiles.map(file => "videolab/" + file)]) {
  version.update(await readFile(source));
}
const revision = version.digest("hex").slice(0, 12);
for (const name of ["browser", "vendor/ffmpeg", "python"]) {
  await mkdir(subdir(name), {recursive: true});
}

const html = (await readFile("web/index.html", "utf8"))
  .replaceAll("__WORKSPACE_KEY__", "")
  .replaceAll("__CLIENT_MODE__", "browser")
  .replaceAll("__PHONE_AVAILABLE__", "no")
  .replace('href="/style.css"', 'href="./style.css"')
  .replace('src="/app.js"', `src="./app.js?v=${revision}"`);
await writeFile(subdir("index.html"), html);
await writeFile(subdir(".nojekyll"), "");
for (const file of ["app.js", "style.css"]) await copyFile("web/" + file, subdir(file));
await cp("browser", subdir("browser"), {recursive: true});
await cp("node_modules/@ffmpeg/ffmpeg/dist/esm", subdir("vendor/ffmpeg"), {
  recursive: true, filter: source => !source.endsWith(".ts")
});
await copyFile("node_modules/jsqr/dist/jsQR.js", subdir("vendor/jsQR.js"));
for (const file of pythonFiles) {
  await copyFile("videolab/" + file, subdir("python/" + file));
}
await copyFile("browser/ffmpeg-wrapper-LICENSE", subdir("vendor/ffmpeg/LICENSE"));
await copyFile("node_modules/jsqr/LICENSE", subdir("vendor/jsQR-LICENSE"));
console.log("Static site built in", output);
