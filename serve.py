"""Autonomous PLE solver using the organizer's taskbridge protocol adapter."""

import asyncio
import base64
import json
import math
import os
import re
import shlex

import httpx

import taskbridge
from prompts import REVIEWER, WORKER

OUTPUT_LIMIT = 18_000
IMAGE_LIMIT = 2_000_000
RETRY_DELAYS = (2, 6, 18, 45)
MIME_IMAGES = {"image/png", "image/jpeg", "image/gif", "image/webp"}
CHECK_FILES = """import json, pathlib, sys
result = {}
for name in sys.argv[1:]:
    path = pathlib.Path(name)
    try:
        result[name] = path.stat().st_size if path.is_file() else None
    except OSError:
        result[name] = None
print(json.dumps(result))
"""


def tool(name, description, properties, optional=()):
    return {"type": "function", "function": {
        "name": name, "description": description,
        "parameters": {"type": "object", "properties": properties,
                       "required": [key for key in properties if key not in optional],
                       "additionalProperties": False},
    }}


STRING = {"type": "string"}
INSPECT = [
    tool("bash", "Run a command in the task container. Each command starts in workdir.",
         {"command": STRING, "timeout_sec": {"type": "integer", "minimum": 1}},
         ("timeout_sec",)),
    tool("read_file", "Read a text file. For larger files use a targeted shell excerpt.",
         {"path": STRING}),
    tool("view_image", "View a PNG, JPEG, GIF or WebP under 2 MB in the task container.",
         {"path": STRING}),
]
MCP_FIND = tool("mcp_find", "Search task app tools by name or description; returns schemas.",
                {"query": STRING})
MCP_CALL = tool("mcp_call", "Call a discovered task app tool using its qualified name.",
                {"name": STRING, "arguments": {"type": "object"}})
WRITE = tool("write_file", "Create or replace a UTF-8 text file in the task container.",
             {"path": STRING, "content": STRING})
CHECKPOINT = tool(
    "checkpoint", "Record completed outputs and a truthful progress summary for interruption.",
    {"paths": {"type": "array", "items": STRING, "maxItems": 40}, "summary": STRING},
)


class ModelError(Exception):
    """A provider failure safe to report without exposing the response body."""


def clipped(text, limit=OUTPUT_LIMIT):
    if len(text) <= limit:
        return text
    half = limit // 2
    return text[:half] + "\n[... clipped; request a narrower excerpt ...]\n" + text[-half:]


def image_type(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return None


def cache_mark(messages):
    marked = list(messages)
    for index in {0, len(marked) - 1}:
        message = marked[index]
        content = message.get("content")
        if isinstance(content, str) and content:
            marked[index] = {**message, "content": [{
                "type": "text", "text": content, "cache_control": {"type": "ephemeral"},
            }]}
        else:
            marked[index] = {**message, "cache_control": {"type": "ephemeral"}}
    return marked


class Agent:
    def __init__(self, session, client, model):
        self.session = session
        self.client = client
        self.model = model
        self.catalog = {}
        self.loaded_servers = set()
        self.paths = []
        self.has_checkpoint = False

    def tools(self, review):
        options = [*INSPECT]
        if self.session.mcp_servers:
            options.extend([MCP_FIND, MCP_CALL])
        if not review:
            options.extend([WRITE, CHECKPOINT])
        return options

    async def complete(self, messages, tools, review):
        request = {
            "model": self.model, "messages": cache_mark(messages), "tools": tools,
            "tool_choice": "auto", "reasoning_effort": "medium" if review else "max",
            "max_completion_tokens": 12_000 if review else 32_000,
        }
        for delay in (*RETRY_DELAYS, None):
            status = None
            try:
                response = await self.client.post("chat/completions", json=request)
                status = response.status_code
                response.raise_for_status()
                result = response.json()
                choice = result["choices"][0]
                message = choice["message"]
                if not isinstance(message, dict):
                    raise TypeError
                usage = result.get("usage") or {}
                await self.session.usage(
                    self.model, usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0),
                    (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0),
                )
                return message, choice.get("finish_reason")
            except httpx.HTTPStatusError:
                if status == 400 and re.search(
                    r"context.?(?:length|window)|prompt is too long|maximum prompt length",
                    response.text, re.I,
                ) and self.compact(messages, aggressive=True):
                    request["messages"] = cache_mark(messages)
                    continue
                if status not in (408, 409, 429) and status < 500:
                    break
            except httpx.TransportError:
                pass
            except (IndexError, KeyError, TypeError, ValueError):
                raise ModelError("The model endpoint returned an invalid response.") from None
            if delay is not None:
                await asyncio.sleep(delay)
        reason = f"HTTP {status}" if status is not None else "connection failure"
        raise ModelError(f"The model request could not be completed ({reason}).")

    @staticmethod
    def compact(messages, aggressive=False):
        changed = False
        older = messages[2:-4] if len(messages) > 6 else []
        for message in older:
            content = message.get("content")
            if message["role"] == "tool" and isinstance(content, str):
                reduced = clipped(content, 1_200 if aggressive else 5_000)
                changed |= reduced != content
                message["content"] = reduced
            if message["role"] == "user" and isinstance(content, list):
                message["content"] = "Earlier tool image omitted from context. Reopen it if needed."
                changed = True
        return changed

    async def discover(self, query):
        failures = []
        for spec in self.session.mcp_servers:
            url = spec.get("url")
            if not url or url in self.loaded_servers:
                continue
            server = taskbridge.MCPClient(self.session, url, timeout_sec=90)
            try:
                await server.initialize()
                entries = await server.list_tools()
            except (taskbridge.MCPError, taskbridge.TaskError):
                failures.append(str(spec.get("name", "app")))
                continue
            self.loaded_servers.add(url)
            for entry in entries:
                self.catalog[f"{spec.get('name', 'app')}:{entry['name']}"] = (server, entry)
        words = re.findall(r"[a-z0-9]+", query.lower())
        matches = []
        for name, (_, entry) in self.catalog.items():
            text = name.lower()
            desc = entry["description"].lower()
            score = sum(3 if word in text else int(word in desc) for word in words)
            if score or not words:
                matches.append((score, name, entry))
        top = sorted(matches, key=lambda item: (-item[0], item[1]))[:5]
        return json.dumps({
            "matches": [{"name": name, "description": entry["description"],
                         "schema": entry["inputSchema"]} for _, name, entry in top],
            "unavailable_servers": failures,
        }, ensure_ascii=False)

    async def call(self, name, args, review, seconds):
        if name == "bash":
            timeout = min(int(args.get("timeout_sec", 120)), max(1, math.floor(seconds)))
            result = await self.session.exec(args["command"], timeout_sec=timeout)
            output = result.get("output", "")
            return (f"Exit {result.get('exit_code')}; timed out: {result.get('timed_out', False)}; "
                    f"relay truncated: {result.get('truncated', False)}\n{output}"), []
        if name == "read_file":
            data = await self.session.read_file(args["path"])
            if b"\0" in data[:4096]:
                return "Binary file. Use a format-aware reader or view_image.", []
            return data.decode("utf-8", "replace"), []
        if name == "view_image":
            data = await self.session.read_file(args["path"])
            mime = image_type(data)
            if not mime or len(data) > IMAGE_LIMIT:
                return "Unsupported image or image exceeds 2 MB. Convert or resize a copy.", []
            return f"Image follows for {args['path']}.", [(mime, base64.b64encode(data).decode())]
        if name == "write_file" and not review:
            size = await self.session.write_file(args["path"], args["content"])
            return f"Wrote {size} bytes to {args['path']}.", []
        if name == "checkpoint" and not review:
            return await self.checkpoint(args["paths"], args["summary"], seconds), []
        if name == "mcp_find":
            return await self.discover(args["query"]), []
        if name == "mcp_call":
            server, entry = self.catalog[args["name"]]
            if review and (entry.get("annotations") or {}).get("readOnlyHint") is False:
                return "This app tool declares that it may mutate state. Use an inspection tool.", []
            result = await server.call_tool(entry["name"], args["arguments"])
            images = []
            content = []
            for part in result.get("content", []):
                if part.get("type") == "image":
                    mime, data = part.get("mimeType"), part.get("data", "")
                    if mime in MIME_IMAGES and len(data) <= IMAGE_LIMIT * 4 // 3 and len(images) < 2:
                        images.append((mime, data))
                    else:
                        content.append({"type": "text", "text": "Image omitted because of size or format."})
                else:
                    content.append(part)
            return json.dumps({**result, "content": content}, ensure_ascii=False), images
        return "Tool unavailable in this phase.", []

    async def checkpoint(self, paths, summary, seconds):
        if not isinstance(paths, list) or len(paths) > 40 or not all(
            isinstance(path, str) and 0 < len(path) <= 4096 and "\0" not in path for path in paths
        ):
            raise ValueError("paths must be a list of at most 40 file paths")
        if not isinstance(summary, str) or not summary.strip():
            raise ValueError("supply a progress summary")
        status = {}
        if paths:
            command = shlex.join(["python3", "-c", CHECK_FILES, *paths])
            result = await self.session.exec(command, timeout_sec=min(15, max(1, int(seconds))))
            if result.get("exit_code") != 0:
                return "File inventory could not be checked. Reopen the outputs before retrying."
            status = json.loads(result["output"])
        self.paths = [path for path, size in status.items() if isinstance(size, int) and size > 0]
        missing = [path for path in status if path not in self.paths]
        report = (f"\n\nFiles confirmed present and nonempty: {', '.join(self.paths)}." if self.paths else "")
        if missing:
            report += f"\n\nMissing or empty at checkpoint: {', '.join(missing)}."
        self.session.final_message = clipped(summary, 6_000) + report
        self.has_checkpoint = True
        return json.dumps({"file_bytes": status, "missing_or_empty": missing})

    async def phase(self, messages, deadline, turns, review=False):
        available = self.tools(review)
        allowed = {item["function"]["name"] for item in available}
        nudges = 0
        try:
            async with asyncio.timeout_at(deadline):
                for _ in range(turns):
                    self.compact(messages)
                    message, finish = await self.complete(messages, available, review)
                    calls = message.get("tool_calls") or []
                    content = message.get("content") or ""
                    if not calls:
                        if content.strip() and finish != "length":
                            messages.append({"role": "assistant", "content": content})
                            return content
                        nudges += 1
                        if nudges > 2:
                            return ""
                        messages.append({"role": "user", "content":
                                         "Continue with a complete answer or the next tool call."})
                        continue
                    turn = {key: message[key] for key in
                            ("role", "content", "tool_calls", "reasoning_content", "reasoning")
                            if key in message}
                    turn["role"] = "assistant"
                    messages.append(turn)
                    images = []
                    for call in calls:
                        fn = call["function"]
                        try:
                            args = json.loads(fn["arguments"] or "{}")
                            if not isinstance(args, dict):
                                raise ValueError("arguments must be an object")
                            if fn["name"] not in allowed:
                                raise ValueError("tool unavailable in this phase")
                            seconds = deadline - asyncio.get_running_loop().time()
                            result, pictures = await self.call(fn["name"], args, review, seconds)
                            images.extend(pictures[:max(0, 2 - len(images))])
                        except (taskbridge.MCPError, taskbridge.TaskError, ValueError, KeyError, TypeError) as exc:
                            result = f"Tool error: {exc}"
                        messages.append({"role": "tool", "tool_call_id": call["id"],
                                         "content": clipped(result)})
                    if images:
                        messages.append({"role": "user", "content": [
                            {"type": "text", "text": "Images from the preceding tool results, in order."},
                            *({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{data}"}}
                              for mime, data in images),
                        ]})
        except TimeoutError:
            return ""
        return ""


def conversation(prompt, task):
    return [{"role": "system", "content": prompt}, {"role": "user", "content": task}]


async def solve(session):
    left = session.time_left()
    if left is None:
        left = 3600
    now = asyncio.get_running_loop().time()
    final_by = now + left - min(15, max(1, left * 0.06))
    worker_by = now + left * 0.70 if left >= 180 else final_by
    model = os.environ.get("MODEL_NAME")
    base = os.environ.get("MODEL_BASE_URL") or os.environ.get("OPENAI_BASE_URL")
    key = os.environ.get("MODEL_API_KEY") or os.environ.get("OPENAI_API_KEY")
    if not all((model, base, key)):
        raise ModelError("Missing evaluator model configuration.")
    task = f"Task working directory: {session.workdir}\n\n{session.instruction}"
    timeout = httpx.Timeout(1800, connect=30)
    async with httpx.AsyncClient(
        base_url=base.rstrip("/") + "/", headers={"Authorization": f"Bearer {key}"}, timeout=timeout,
    ) as client:
        agent = Agent(session, client, model)
        work = conversation(WORKER, task)
        try:
            summary = await agent.phase(work, worker_by, 96)
            if summary:
                session.final_message = summary
            clock = asyncio.get_running_loop().time
            if worker_by < final_by and clock() + 55 < final_by and (summary or agent.has_checkpoint):
                review = conversation(REVIEWER, f"{task}\n\nWorker summary:\n{session.final_message}")
                verdict = await agent.phase(review, clock() + (final_by - clock()) * 0.53, 28, review=True)
                if verdict and verdict.strip(".*_ \n").upper() != "PASS" and clock() + 20 < final_by:
                    # A timeout can interrupt a tool call, leaving an incomplete turn.
                    # Repair begins with a fresh conversation and the on-disk state.
                    repair = conversation(WORKER, f"{task}\n\nPrior summary:\n{session.final_message}"
                                          f"\n\nReview findings:\n{verdict}\nAddress actionable findings,"
                                          " reopen changed files, and give the updated summary.")
                    repaired = await agent.phase(repair, final_by, 32)
                    if repaired:
                        session.final_message = repaired
            elif not summary and clock() + 20 < final_by:
                retry = conversation(WORKER, f"{task}\n\nResume from the current on-disk state."
                                     f"\n\nLatest checkpoint:\n{session.final_message}")
                recovered = await agent.phase(retry, final_by, 24)
                if recovered:
                    session.final_message = recovered
        except ModelError as exc:
            await session.log(str(exc))
            if not session.final_message:
                raise
    return session.final_message or "The task ended before a deliverable was confirmed."


if __name__ == "__main__":
    taskbridge.run(solve)
