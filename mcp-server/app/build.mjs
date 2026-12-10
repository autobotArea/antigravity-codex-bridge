import { build } from "esbuild";
import { readFile, rename, writeFile } from "node:fs/promises";
import { fileURLToPath } from "node:url";

const appDir = fileURLToPath(new URL("./", import.meta.url));
const output = new URL("../monitor.html", import.meta.url);
const pending = new URL(`../.monitor-${process.pid}.html`, import.meta.url);

const [template, script, style] = await Promise.all([
  readFile(new URL("./src/template.html", import.meta.url), "utf8"),
  build({
    absWorkingDir: appDir,
    entryPoints: ["src/main.ts"],
    bundle: true,
    format: "iife",
    platform: "browser",
    target: "es2022",
    charset: "utf8",
    minifySyntax: true,
    minifyWhitespace: true,
    legalComments: "inline",
    write: false,
  }),
  build({
    absWorkingDir: appDir,
    entryPoints: ["src/styles.css"],
    minify: true,
    write: false,
  }),
]);

const html = template
  .replace("/* INLINE_CSS */", () => style.outputFiles[0].text.replace(/<\/style/gi, "<\\/style"))
  .replace("/* INLINE_JS */", () => script.outputFiles[0].text.replace(/<\/script/gi, "<\\/script"));
await writeFile(pending, html, "utf8");
await rename(pending, output);
console.log(`monitor.html ${Buffer.byteLength(html)} bytes`);
