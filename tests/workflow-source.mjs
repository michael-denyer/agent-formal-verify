// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only
import assert from "node:assert/strict";
import { readdirSync, readFileSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { command, root } from "./helpers.mjs";

export const read = (path) => readFileSync(join(root, path), "utf8");
export const workflows = () => readdirSync(join(root, ".github/workflows")).filter((name) => /\.ya?ml$/.test(name)).sort();

// --- Zero-dependency fail-closed YAML parser covering GitHub Actions workflow syntax ---

function canStartQuote(text, index) {
  if (index === 0) return true;
  const prev = text[index - 1];
  return /[\s:,\[\{]/.test(prev);
}

function stripYamlComment(text) {
  let quote = null;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quote === "'") {
      if (ch === "'" && text[i + 1] === "'") i += 1;
      else if (ch === "'") quote = null;
    } else if (quote === '"') {
      if (ch === "\\") i += 1;
      else if (ch === '"') quote = null;
    } else if ((ch === "'" || ch === '"') && canStartQuote(text, i)) {
      quote = ch;
    } else if (ch === "#" && (i === 0 || /\s/.test(text[i - 1]))) {
      return text.slice(0, i).trimEnd();
    }
  }
  return text.trimEnd();
}

function splitFlow(text) {
  const parts = [];
  let start = 0;
  let depth = 0;
  let quote = null;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quote === "'") {
      if (ch === "'" && text[i + 1] === "'") i += 1;
      else if (ch === "'") quote = null;
    } else if (quote === '"') {
      if (ch === "\\") i += 1;
      else if (ch === '"') quote = null;
    } else if ((ch === "'" || ch === '"') && canStartQuote(text, i)) {
      quote = ch;
    } else if (ch === "{" || ch === "[") {
      depth += 1;
    } else if (ch === "}" || ch === "]") {
      depth -= 1;
    } else if (ch === "," && depth === 0) {
      parts.push(text.slice(start, i).trim());
      start = i + 1;
    }
  }
  assert.equal(quote, null, `unclosed quote in flow collection: ${text}`);
  assert.equal(depth, 0, `unbalanced flow collection: ${text}`);
  const tail = text.slice(start).trim();
  if (tail) parts.push(tail);
  return parts;
}

function findMappingColon(text) {
  let quote = null;
  let depth = 0;
  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (quote === "'") {
      if (ch === "'" && text[i + 1] === "'") i += 1;
      else if (ch === "'") quote = null;
    } else if (quote === '"') {
      if (ch === "\\") i += 1;
      else if (ch === '"') quote = null;
    } else if ((ch === "'" || ch === '"') && canStartQuote(text, i)) {
      quote = ch;
    } else if (ch === "{" || ch === "[") {
      depth += 1;
    } else if (ch === "}" || ch === "]") {
      depth -= 1;
    } else if (ch === ":" && depth === 0 && (i + 1 === text.length || /\s/.test(text[i + 1]))) {
      return i;
    }
  }
  return -1;
}

function parseScalar(raw) {
  const value = stripYamlComment(raw).trim();
  if (value === "" || value === "null" || value === "~") return null;
  assert.ok(!/^[&*]\S/.test(value), `unsupported YAML anchor/alias: ${value}`);
  if (value === "true") return true;
  if (value === "false") return false;
  if (/^-?\d+$/.test(value)) return Number(value);
  if (value.startsWith('"')) {
    assert.ok(value.endsWith('"') && value.length >= 2, `unclosed double-quoted scalar: ${value}`);
    return JSON.parse(value);
  }
  if (value.startsWith("'")) {
    assert.ok(value.endsWith("'") && value.length >= 2, `unclosed single-quoted scalar: ${value}`);
    return value.slice(1, -1).replaceAll("''", "'");
  }
  if (value.startsWith("[")) {
    assert.ok(value.endsWith("]"), `unclosed flow sequence: ${value}`);
    const inner = value.slice(1, -1).trim();
    return inner ? splitFlow(inner).map(parseScalar) : [];
  }
  if (value.startsWith("{")) {
    assert.ok(value.endsWith("}"), `unclosed flow mapping: ${value}`);
    const inner = value.slice(1, -1).trim();
    const obj = {};
    if (!inner) return obj;
    for (const pair of splitFlow(inner)) {
      const colon = findMappingColon(pair);
      assert.notEqual(colon, -1, `invalid flow mapping entry: ${pair}`);
      const prop = String(parseScalar(pair.slice(0, colon)));
      obj[prop] = parseScalar(pair.slice(colon + 1));
    }
    return obj;
  }
  return value;
}

function foldBlockLines(rawLines) {
  let out = "";
  let blankRun = 0;
  for (let i = 0; i < rawLines.length; i += 1) {
    const line = rawLines[i];
    if (line === "") {
      blankRun += 1;
      continue;
    }
    if (out !== "") {
      out += blankRun > 0 ? "\n".repeat(blankRun) : " ";
    } else if (blankRun > 0) {
      out += "\n".repeat(blankRun);
    }
    blankRun = 0;
    out += line;
  }
  return out;
}

export function parseYaml(text) {
  const lines = text.replaceAll("\r\n", "\n").split("\n");
  let pos = 0;

  const peek = () => {
    while (pos < lines.length) {
      const line = lines[pos];
      if (!line.trim() || line.trimStart().startsWith("#")) pos += 1;
      else break;
    }
    if (pos >= lines.length) return null;
    const line = lines[pos];
    return { indent: line.length - line.trimStart().length, content: line.trimStart(), raw: line };
  };

  // Optional YAML document start marker.
  const startDoc = peek();
  if (startDoc && startDoc.indent === 0 && startDoc.content === "---") pos += 1;

  function readBlockScalar(parentIndent, header) {
    const match = header.match(/^([|>])(?:([+-])([1-9]?)|([1-9])([+-]?))?$/);
    assert.ok(match, `unsupported block scalar header: ${header}`);
    const style = match[1];
    const chomp = match[2] || match[5] || "";
    const explicit = match[3] || match[4] || "";
    const rawLines = [];
    let blockIndent = explicit ? parentIndent + Number(explicit) : null;
    while (pos < lines.length) {
      const line = lines[pos];
      if (!line.trim()) {
        rawLines.push("");
        pos += 1;
        continue;
      }
      const ind = line.length - line.trimStart().length;
      if (ind <= parentIndent) break;
      if (blockIndent === null) blockIndent = ind;
      rawLines.push(line.slice(Math.min(blockIndent, line.length)));
      pos += 1;
    }
    let trailing = 0;
    while (rawLines.length > 0 && rawLines.at(-1) === "") {
      rawLines.pop();
      trailing += 1;
    }
    const joined = style === ">" ? foldBlockLines(rawLines) : rawLines.join("\n");
    if (chomp === "-") return joined;
    if (chomp === "+") return joined + "\n".repeat(trailing + 1);
    return joined + "\n";
  }

  function parseValue(parentIndent, rest) {
    const cleaned = stripYamlComment(rest).trim();
    if (/^[|>](?:[+-][1-9]?|[1-9][+-]?|)$/.test(cleaned)) return readBlockScalar(parentIndent, cleaned);
    if (cleaned !== "") return parseScalar(cleaned);
    const next = peek();
    if (!next || next.indent < parentIndent) return null;
    if (next.indent === parentIndent) {
      // YAML 1.2 allows indentless block sequences under a mapping value (e.g. `steps:\n    - uses: ...`).
      if (next.content.startsWith("- ") || next.content === "-" || /^-\s+/.test(next.content)) {
        return parseSequence(next.indent);
      }
      return null;
    }
    return parseNode(next.indent);
  }

  function parseSequence(indent) {
    const arr = [];
    while (true) {
      const next = peek();
      if (!next || next.indent < indent) break;
      if (next.indent === 0 && next.content === "...") break;
      assert.equal(next.indent, indent, `unexpected indentation in YAML sequence at line ${pos + 1}: ${next.raw}`);
      const dashMatch = next.content.match(/^-(\s+)?(.*)$/);
      if (!dashMatch || (dashMatch[2] !== "" && !dashMatch[1])) break;
      pos += 1;
      const afterDash = dashMatch[2];
      const itemIndent = indent + 1 + (dashMatch[1] ? dashMatch[1].length : 1);
      const colon = findMappingColon(afterDash);
      if (colon !== -1 && !afterDash.startsWith("{") && !afterDash.startsWith("[")) {
        const obj = {};
        const prop = String(parseScalar(afterDash.slice(0, colon)));
        obj[prop] = parseValue(itemIndent, afterDash.slice(colon + 1));
        while (true) {
          const cont = peek();
          if (!cont || cont.indent < itemIndent) break;
          assert.equal(cont.indent, itemIndent, `unexpected indentation in YAML sequence mapping at line ${pos + 1}: ${cont.raw}`);
          const contColon = findMappingColon(cont.content);
          assert.notEqual(contColon, -1, `expected YAML mapping entry at line ${pos + 1}: ${cont.raw}`);
          pos += 1;
          const contProp = String(parseScalar(cont.content.slice(0, contColon)));
          obj[contProp] = parseValue(itemIndent, cont.content.slice(contColon + 1));
        }
        arr.push(obj);
      } else {
        arr.push(parseValue(indent, afterDash));
      }
    }
    return arr;
  }

  function parseMapping(indent) {
    const obj = {};
    while (true) {
      const next = peek();
      if (!next || next.indent < indent) break;
      if (next.indent === 0 && next.content === "...") break;
      assert.equal(next.indent, indent, `unexpected indentation in YAML mapping at line ${pos + 1}: ${next.raw}`);
      const colon = findMappingColon(next.content);
      assert.notEqual(colon, -1, `expected YAML mapping entry at line ${pos + 1}: ${next.raw}`);
      pos += 1;
      const prop = String(parseScalar(next.content.slice(0, colon)));
      obj[prop] = parseValue(indent, next.content.slice(colon + 1));
    }
    return obj;
  }

  function parseNode(indent) {
    const next = peek();
    if (!next) return null;
    if (next.content === "-" || /^-\s+/.test(next.content)) return parseSequence(indent);
    return parseMapping(indent);
  }

  const first = peek();
  const result = first ? parseNode(first.indent) : {};
  const trailing = peek();
  if (trailing && trailing.indent === 0 && trailing.content === "...") pos += 1;
  const leftover = peek();
  assert.equal(leftover, null, `YAML parser stopped before EOF at line ${pos + 1}: ${leftover?.raw}`);
  return result;
}

// --- Shell command tokenizer (handles continuations inside lexer, quotes, comments, subshells, keywords) ---

const SHELL_PREFIX_KEYWORDS = new Set([
  "{", "}", "!", "if", "then", "elif", "else", "while", "until", "do", "time", "command", "exec", "env",
]);

export function shellCommands(script) {
  const commands = [];
  let current = [];
  let token = "";
  let inToken = false;
  let quote = null;

  const pushToken = () => {
    if (inToken) {
      current.push(token);
      token = "";
      inToken = false;
    }
  };
  const pushCommand = () => {
    pushToken();
    while (current.length > 0 && current.at(-1) === "}") current.pop();
    while (current.length > 0) {
      const head = current[0];
      if (SHELL_PREFIX_KEYWORDS.has(head) || /^[A-Za-z_][A-Za-z0-9_]*=/.test(head)) {
        current.shift();
      } else {
        break;
      }
    }
    if (current.length > 0) commands.push(current);
    current = [];
  };

  for (let i = 0; i < script.length; i += 1) {
    const ch = script[i];
    if (quote === "'") {
      if (ch === "'") quote = null;
      else token += ch;
    } else if (quote === '"') {
      if (ch === "\\" && (script[i + 1] === "\n" || (script[i + 1] === "\r" && script[i + 2] === "\n"))) {
        i += script[i + 1] === "\r" ? 2 : 1;
      } else if (ch === "\\" && i + 1 < script.length && '"\\$`'.includes(script[i + 1])) {
        i += 1;
        token += script[i];
      } else if (ch === '"') {
        quote = null;
      } else {
        token += ch;
      }
    } else if (ch === "'" || ch === '"') {
      quote = ch;
      inToken = true;
    } else if (ch === "\\" && (script[i + 1] === "\n" || (script[i + 1] === "\r" && script[i + 2] === "\n"))) {
      i += script[i + 1] === "\r" ? 2 : 1;
    } else if (ch === "#" && !inToken) {
      while (i < script.length && script[i] !== "\n") i += 1;
      pushCommand();
    } else if (ch === "\n" || ch === ";" || ch === "`") {
      pushCommand();
    } else if (ch === "$" && script[i + 1] === "(") {
      i += 1;
      pushCommand();
    } else if (ch === "(" || ch === ")") {
      pushCommand();
    } else if ((ch === "&" && script[i + 1] === "&") || (ch === "|" && script[i + 1] === "|")) {
      i += 1;
      pushCommand();
    } else if (ch === "|") {
      pushCommand();
    } else if (ch === "&") {
      // Preserve fd redirections like >&2, <&0, &>; split standalone background `&`.
      const prev = script[i - 1] || "";
      const next = script[i + 1] || "";
      if (prev === ">" || prev === "<" || next === ">") {
        token += ch;
        inToken = true;
      } else {
        pushCommand();
      }
    } else if (/\s/.test(ch)) {
      pushToken();
    } else if (ch === "\\" && i + 1 < script.length) {
      i += 1;
      token += script[i];
      inToken = true;
    } else {
      token += ch;
      inToken = true;
    }
  }
  pushCommand();
  return commands;
}

export function loadWorkflow(file) {
  return parseYaml(read(join(".github/workflows", file)));
}

export function jobStep(file, jobId, stepName, doc = loadWorkflow(file)) {
  const jobDef = doc.jobs?.[jobId];
  assert.ok(jobDef, `${file} has no ${jobId} job`);
  assert.ok(Array.isArray(jobDef.steps), `${file} job ${jobId} has no steps array`);
  const matches = jobDef.steps.filter((step) => step.name === stepName);
  assert.equal(matches.length, 1, `${file} job ${jobId}: expected 1 step named "${stepName}", found ${matches.length}`);
  return matches[0];
}
