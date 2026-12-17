// Copyright (c) 2026 Michael Denyer
// SPDX-License-Identifier: GPL-3.0-only


export const use = (id, name, input) => ({ type: "assistant", message: { id: `m-${id}`, role: "assistant", content: [{ type: "tool_use", id, name, input }] } });
export const result = (id, content, isError = false) => ({ type: "user", message: { role: "user", content: [{ type: "tool_result", tool_use_id: id, content, is_error: isError }] } });
export const notice = (id, status, outputFile) => ({ type: "system", subtype: "task_notification", tool_use_id: id, status, output_file: outputFile });
export const trace = (events, cwd = "/ws") => [{ type: "system", subtype: "init", cwd }, ...events].map((e) => JSON.stringify(e)).join("\n") + "\n";

export const step = (name, input, output = "", error = false) => [name, input, output, error];
export function claudeStream(steps, reply = "done", cwd = "/ws") {
  const events = [];
  steps.forEach(([name, input, output, error], i) => {
    events.push(use(`t${i}`, name, input), result(`t${i}`, output, error));
  });
  events.push({ type: "assistant", message: { id: "mz", content: [{ type: "text", text: reply }] } });
  return trace(events, cwd);
}
export const shellStep = (command, output = "", error = false) => step("Bash", { command }, output, error);
export const editStep = (path, error = false) => step("Edit", { file_path: `/ws/${path}` }, "", error);
