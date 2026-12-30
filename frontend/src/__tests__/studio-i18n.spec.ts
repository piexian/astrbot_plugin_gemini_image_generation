import { existsSync, readdirSync, readFileSync } from "node:fs";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import vm from "node:vm";
import { describe, expect, it } from "vite-plus/test";

const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), "../../..");
const FRONTEND = join(ROOT, "frontend");
const I18N_DIR = join(ROOT, ".astrbot-plugin", "i18n");

const LOCALES = ["en-US", "ja-JP", "ru-RU"] as const;
const ALL_LOCALES = ["zh-CN", ...LOCALES] as const;

const ZH = /[\u4e00-\u9fff]/;
const SKIP_LINE = /console\.(log|warn|error|info|debug)/;
const COMMENT_LINE = /^\s*(\/\/|\/\*|\*)/;
const PLACEHOLDER = /\{v\d+\}/g;

function readDirSources(relDir: string, exts: string[]): string {
  const dir = join(FRONTEND, "src", relDir);
  const files = readdirSync(dir, { withFileTypes: true })
    .filter((entry) => entry.isFile() && exts.some((ext) => entry.name.endsWith(ext)))
    .map((entry) => entry.name)
    .sort();
  return files.map((name) => readFileSync(join(dir, name), "utf-8")).join("\n");
}

const APP = readFileSync(join(FRONTEND, "src", "app.js"), "utf-8");
const HTML = readFileSync(join(FRONTEND, "index.html"), "utf-8");

const VIEW_SOURCES: ReadonlyArray<readonly [string, string]> = [
  ["app.js", APP],
  ["provider-config/*.vue", readDirSources("provider-config", [".vue"])],
  ["templates/*.vue", readDirSources("templates", [".vue"])],
  ["limits/*.vue", readDirSources("limits", [".vue"])],
  ["gallery/*.vue", readDirSources("gallery", [".vue"])],
  ["references/*", readDirSources("references", [".vue", ".ts"])],
  ["keywords/*", readDirSources("keywords", [".vue", ".ts"])],
  ["progress/*.vue", readDirSources("progress", [".vue"])],
  ["workbench/*", readDirSources("workbench", [".vue", ".ts"])],
];

const BARE_ZH_SOURCES: ReadonlyArray<readonly [string, string]> = VIEW_SOURCES.filter(
  ([label]) => label !== "references/*" && label !== "keywords/*",
);

interface LocaleBundle {
  views: { studio: { title: unknown } };
  strings: Record<string, string>;
}

function loadLocale(locale: string): LocaleBundle {
  return JSON.parse(readFileSync(join(I18N_DIR, `${locale}.json`), "utf-8")) as LocaleBundle;
}

function collectKeys(): Set<string> {
  const keys = new Set<string>();
  const callPattern = /\bt\(\s*(['"])(.+?)\1/g;
  for (const [, src] of VIEW_SOURCES) {
    for (const match of src.matchAll(callPattern)) {
      if (match[2]) {
        keys.add(match[2]);
      }
    }
  }
  const htmlPattern = /data-i18n(?:-[a-z-]+)?="([^"]+)"/g;
  for (const match of HTML.matchAll(htmlPattern)) {
    if (match[1]) {
      keys.add(match[1]);
    }
  }
  return keys;
}

describe("Studio i18n consistency", () => {
  it("provides locale files and view titles for all dashboard locales", () => {
    for (const locale of ALL_LOCALES) {
      const file = join(I18N_DIR, `${locale}.json`);
      expect(existsSync(file), locale).toBe(true);
      const title = loadLocale(locale).views.studio.title;
      expect(typeof title === "string" && title.trim().length > 0, locale).toBe(true);
    }
  });

  it("keeps translation keys aligned with source strings", () => {
    const source = collectKeys();
    expect(source.size).toBeGreaterThan(0);
    for (const locale of LOCALES) {
      const table = loadLocale(locale).strings;
      const keys = new Set(Object.keys(table));
      const missing = [...source].filter((key) => !keys.has(key)).sort();
      const extra = [...keys].filter((key) => !source.has(key)).sort();
      expect(missing, `${locale} 缺翻译`).toEqual([]);
      expect(extra, `${locale} 多余翻译`).toEqual([]);
    }
  });

  it("matches interpolation placeholders between keys and translations", () => {
    for (const locale of LOCALES) {
      const table = loadLocale(locale).strings;
      for (const [key, value] of Object.entries(table)) {
        expect(value.match(PLACEHOLDER) ?? [], `${locale}: ${key}`).toEqual(
          key.match(PLACEHOLDER) ?? [],
        );
      }
    }
  });

  it("has no bare Chinese display strings in JS/Vue sources", () => {
    const leftovers: Array<[string, number, string]> = [];
    const literalPattern = /(['"])([^'"\n]*[\u4e00-\u9fff][^'"\n]*)\1/g;
    for (const [fname, src] of BARE_ZH_SOURCES) {
      const lines = src.split("\n");
      for (let i = 0; i < lines.length; i += 1) {
        const line = lines[i] ?? "";
        if (SKIP_LINE.test(line) || COMMENT_LINE.test(line)) {
          continue;
        }
        const prev = i >= 1 ? (lines[i - 1] ?? "") : "";
        for (const match of line.matchAll(literalPattern)) {
          const prefix = `${prev}\n${line.slice(0, match.index)}`.trimEnd();
          if (prefix.endsWith("t(") || prefix.endsWith("this.t(")) {
            continue;
          }
          leftovers.push([fname, i + 1, (match[2] ?? "").slice(0, 40)]);
        }
      }
    }
    expect(leftovers).toEqual([]);
  });

  it("has no bare Chinese text nodes in index.html", () => {
    const leftovers: Array<[number, string]> = [];
    const nodePattern = />([^<>]*[\u4e00-\u9fff][^<>]*)</g;
    const lines = HTML.split("\n");
    for (let i = 0; i < lines.length; i += 1) {
      const line = lines[i] ?? "";
      if (!ZH.test(line) || line.trim().startsWith("<!--") || line.includes("<!DOCTYPE")) {
        continue;
      }
      for (const match of line.matchAll(nodePattern)) {
        const start = match.index ?? 0;
        const window = line.slice(Math.max(0, start - 160), start);
        if (window.includes("data-i18n")) {
          continue;
        }
        leftovers.push([i + 1, (match[1] ?? "").slice(0, 40)]);
      }
    }
    expect(leftovers).toEqual([]);
  });

  it("handles lookup, interpolation, zh fallback, and locale reload in app.js I18n", () => {
    const start = APP.indexOf("const I18n = {");
    const marker = APP.indexOf("const t = (key, vars) => I18n.t(key, vars);");
    const end = APP.indexOf("\n", marker) + 1;
    const moduleSrc = APP.slice(start, end);

    const en = {
      strings: {
        取消: "Cancel",
        "张数: {v0} / {v1}": "Count: {v0} / {v1}",
      },
    };
    const ctx = { locale: "en-US", i18n: { "en-US": en } };
    const reloaded: number[] = [];
    const applied: Array<[string, string]> = [];
    const fakeDocument = {
      documentElement: {
        setAttribute: (k: string, v: string) => applied.push([k, v]),
        lang: "",
      },
      querySelectorAll: () => [],
    };
    const sandbox: Record<string, unknown> = {
      BridgeClient: {
        getContext: () => ctx,
        onContext: () => () => {},
      },
      document: fakeDocument,
      location: { reload: () => reloaded.push(1) },
      console,
      setTimeout: () => {},
    };
    vm.createContext(sandbox);
    vm.runInContext(`${moduleSrc}\nthis.I18n = I18n; this.t = t;`, sandbox);

    const i18n = sandbox.I18n as {
      locale: string;
      sync: (next: Record<string, unknown>) => void;
    };
    const translate = sandbox.t as (key: string, vars?: Record<string, unknown>) => string;

    i18n.sync(ctx);
    expect(reloaded).toEqual([]);
    expect(fakeDocument.documentElement.lang).toBe("en-US");
    expect(translate("取消")).toBe("Cancel");
    expect(translate("张数: {v0} / {v1}", { v0: 2, v1: 4 })).toBe("Count: 2 / 4");
    expect(translate("不存在的串")).toBe("不存在的串");

    // 中文用户不得落到 en-US：zh-CN 表无 strings，应直接用中文原文。
    i18n.locale = "zh-CN";
    expect(translate("取消")).toBe("取消");
    expect(translate("张数: {v0} / {v1}", { v0: 2, v1: 4 })).toBe("张数: 2 / 4");
    i18n.locale = "zh-TW";
    expect(translate("取消")).toBe("取消");

    i18n.locale = "fr-FR";
    expect(translate("取消")).toBe("Cancel");

    i18n.sync({ locale: "ja-JP", i18n: {} });
    expect(reloaded).toHaveLength(1);
    i18n.sync({ locale: "ja-JP", i18n: {}, isDark: true });
    expect(reloaded).toHaveLength(1);
  });
});
