import { readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { describe, expect, it } from "vite-plus/test";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "../../..");
const APP = readFileSync(join(ROOT, "frontend", "src", "app.js"), "utf-8");

function imageLoaderSource(): string {
  const start = APP.indexOf("const ImageLoader = {");
  const end = APP.indexOf("// 3. BridgeClient", start);
  expect(start).toBeGreaterThanOrEqual(0);
  expect(end).toBeGreaterThan(start);
  return APP.slice(start, end);
}

describe("Studio image loading boundary", () => {
  it("loads image bytes through the Dashboard bridge without browser credentials", () => {
    const source = imageLoaderSource();

    expect(source).toContain("BridgeClient.get(");
    expect(source).toContain("webui/image_b64/");
    expect(source).toContain("data:${mime};base64,${b64}");
    expect(source).not.toContain("localStorage");
    expect(source).not.toContain("fetch(");
    expect(APP).not.toContain("SAFE_IMAGE_PATH_PREFIX");
    expect(APP).not.toContain("图片已随配额自动清理");
    expect(APP).not.toContain("原图已随存储配额自动清理");
    expect(APP).toContain("图片加载失败或已清理");
  });
});
