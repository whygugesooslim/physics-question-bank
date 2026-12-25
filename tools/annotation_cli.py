"""Command-line adapters used only by the optional concept annotation tools."""
import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import shutil
import signal
import subprocess
from tempfile import TemporaryDirectory

from init_db import ROOT, json_line

LOCAL_DEFAULTS = ROOT / 'config/annotation_local.json'
ENGINES = ('codex', 'agy', 'codebuddy')
ANSWER_SCHEMA = json.dumps({'type': 'object', 'properties': {'answer': {'type': 'string'}},
                            'required': ['answer'], 'additionalProperties': False})
FEATURES = ('unified_exec', 'shell_tool', 'apps', 'plugins', 'hooks', 'multi_agent', 'multi_agent_v2',
            'memories', 'incremental_tools', 'incremental_tools_legacy')


@dataclass(frozen=True)
class Seat:
    engine: str
    model: str

    @property
    def label(self):
        return f'{self.engine}:{self.model}'


def model_name(value):
    if not isinstance(value, str) or not value.strip() or len(value.splitlines()) != 1:
        raise argparse.ArgumentTypeError('请指定非空的单行模型名')
    return value.strip()


def seat_arg(text):
    engine, _, model = text.partition(':') if isinstance(text, str) else ('', '', '')
    if engine not in ENGINES or not model:
        raise argparse.ArgumentTypeError('席位格式为 codex:模型、agy:模型或 codebuddy:模型')
    return Seat(engine, model_name(model))


def defaults():
    if not LOCAL_DEFAULTS.is_file():
        return {}
    settings = json.loads(LOCAL_DEFAULTS.read_text(encoding='utf-8-sig'))
    if not isinstance(settings, dict):
        raise ValueError('annotation_local.json 须为 JSON 对象')
    return settings


def scan_model(model):
    if model is None:
        model = defaults().get('scan_model')
    if model is None:
        raise ValueError('请用 --model 指定本机可用的 Codex 模型')
    return model_name(model)


def jury_seats(seats, judge):
    settings = defaults() if seats is None or judge is None else {}
    if seats is None:
        labels = settings.get('seats', [])
        if not isinstance(labels, list):
            raise ValueError('annotation_local.json 中的 seats 须为数组')
        seats = [seat_arg(label) for label in labels]
    if len(seats) != 3:
        raise ValueError('jury 需指定恰好三个 --seat')
    if judge is None:
        if 'judge' not in settings:
            raise ValueError('jury 需用 --judge 指定裁决席')
        judge = seat_arg(settings['judge'])
    return seats, judge


def executable(engine):
    key = f'PHYSICS_{engine.upper()}_BIN'
    path = shutil.which(os.environ.get(key) or engine)
    if not path:
        raise FileNotFoundError(f'找不到 {engine} CLI，请加入 PATH 或配置 {key}')
    return str(Path(path).resolve())


def _run(argv, data, timeout, folder):
    with subprocess.Popen(
        argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
        cwd=folder, start_new_session=os.name == 'posix',
    ) as process:
        try:
            stdout, stderr = process.communicate(data, timeout=timeout)
        except subprocess.TimeoutExpired:
            if os.name == 'posix':
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            else:
                process.kill()
            process.communicate()
            raise
    return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


def invoke_closed_book(seat, prompt, timeout, *, binary, images=(), output_schema=None, reasoning_effort='low'):
    with TemporaryDirectory(prefix='concept-seat-') as work:
        argv = [binary, 'exec', '--ephemeral', '--ignore-user-config', '--ignore-rules', '--skip-git-repo-check',
                '--sandbox', 'read-only', '--json', '-m', seat.model, '-c', 'web_search="disabled"',
                '-c', 'mcp_servers={}', '-c', f'model_reasoning_effort="{reasoning_effort}"']
        if reasoning_effort == 'high':
            argv.extend(('--disable', 'fast_mode', '--disable', 'ultrafast_mode'))
        for feature in FEATURES:
            argv.extend(('--disable', feature))
        if output_schema is not None:
            schema_path = Path(work)/'output_schema.json'
            schema_path.write_text(json_line(output_schema),encoding='utf-8')
            argv.extend(('--output-schema', str(schema_path)))
        for index, (suffix, raw) in enumerate(images, 1):
            path = Path(work) / f'attachment-{index:03d}{suffix}'
            path.write_bytes(raw)
            argv.extend(('--image', str(path)))
        # '--' ends the variadic image option before the stdin prompt marker.
        result = _run([*argv, '--', '-'], prompt, timeout, work)
    if result.returncode and ('401' in result.stderr or 'Authentication required' in result.stderr):
        raise ValueError('401 认证失败')
    events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    if any(event.get('item', {}).get('type') in ('command_execution', 'mcp_tool_call', 'web_search',
                                                'collab_tool_call', 'dynamic_tool_call', 'file_change')
           for event in events):
        raise ValueError('闭卷席位出现工具调用，丢弃该批输出')
    if result.returncode or not any(event.get('type') == 'turn.completed' for event in events):
        failure = next((event.get('message', '') for event in reversed(events) if event.get('type') == 'error'), '')
        raise ValueError(f'Codex 未成功结束（{result.returncode}）：{failure or result.stderr[-220:]}')
    return next((event['item']['text'] for event in reversed(events) if event.get('type') == 'item.completed'
                 and event.get('item', {}).get('type') == 'agent_message'), '')


def invoke(seat, prompt, timeout):
    binary = executable(seat.engine)
    if seat.engine == 'codex':
        return invoke_closed_book(seat, prompt, timeout, binary=binary)
    if seat.engine == 'codebuddy':
        argv = [binary, '-p', '--model', seat.model, '--output-format', 'json', '--no-session-persistence',
                '--tools', '', '--strict-mcp-config', '--mcp-config', '{"mcpServers":{}}']
        data = prompt + '\n'
    elif seat.engine == 'agy':
        argv = [binary, '--model', seat.model, '--sandbox', '--disable-slash-commands', '--input-format',
                'stream-json', '--output-format', 'stream-json', '--print-timeout', '0s', '--json-schema',
                ANSWER_SCHEMA, '--settings', '{"permissions":{"deny":["*"]}}']
        data = json_line({'event': 'user', 'message': {'content': prompt}}) + '\n'
    else:
        raise ValueError(f'未知标注工具 {seat.engine}')
    with TemporaryDirectory(prefix='concept-cli-') as folder:
        result = _run(argv, data, timeout, folder)
    stdout, stderr = result.stdout, result.stderr
    if result.returncode or not stdout.strip():
        if '401' in stderr or 'Authentication required' in stderr:
            raise ValueError('401 认证失败')
        raise ValueError(f'CLI 退出码 {result.returncode}，{stderr.strip()[-220:] or "无正文"}')
    if seat.engine == 'codebuddy':
        event = json.loads(stdout)
        if event.get('is_error') or event.get('subtype') != 'success':
            raise ValueError(f'CodeBuddy 无成功终态：{event.get("subtype")}')
        return event['result']
    events = [json.loads(line) for line in stdout.splitlines() if line.strip()]
    final = next((event['result'] for event in reversed(events) if event.get('event') == 'result'), {})
    if final.get('status') != 'SUCCESS':
        raise ValueError(f'Antigravity 无成功终态：{final.get("status")}')
    return final['structured_output']['answer']
