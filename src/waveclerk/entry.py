from argparse import ArgumentParser
from functools import lru_cache
import json
from pathlib import Path
import re

from flask import Flask, jsonify, render_template, request
from werkzeug.exceptions import BadRequest, RequestEntityTooLarge, UnsupportedMediaType

from .pipeline import DISPLAY, MODULES, execute, open_fixture, preview
from .release_gate.service import validate_slots

app = Flask(__name__, static_folder='web/static', template_folder='web/templates')
app.config['MAX_CONTENT_LENGTH'] = 1_500_000
app.json.sort_keys = False


def validate_parameters(capacity, strategy, review_slots):
    if type(capacity) is not int or not 1 <= capacity <= 60:
        raise ValueError('额度应是 1 到 60 的整数')
    if not isinstance(strategy, str) or strategy not in {'balanced', 'focus'}:
        raise ValueError('策略应是 balanced 或 focus')
    validate_slots(review_slots)
    return capacity, strategy, review_slots


@lru_cache(maxsize=8)
def sample(capacity=12, strategy='balanced', review_slots=6):
    return preview(capacity, strategy, review_slots)


@app.get('/')
def home():
    return render_template('desk.html', modules=MODULES, display=DISPLAY)


@app.get('/health')
def health():
    return {'status': 'ok', 'service': 'waveclerk'}


@app.get('/api/waveclerk/overview')
def overview():
    return jsonify(sample())


@app.post('/api/waveclerk/run')
def run_case():
    try:
        posted = request.get_json()
        if not isinstance(posted, dict) or posted.keys() - {'capacity', 'strategy', 'records', 'as_of', 'review_slots'}:
            raise ValueError('请求字段无效')
        mode = posted.get('strategy', 'balanced')
        review_slots = posted.get('review_slots', 6)
        capacity, strategy, review_slots = validate_parameters(posted.get('capacity', 12), mode, review_slots)
        if 'records' not in posted:
            if 'as_of' in posted:
                raise ValueError('导入截止日需要同时提交 records')
            return jsonify(sample(capacity, strategy, review_slots))
        as_of = posted.get('as_of', 96)
        if type(as_of) is not int or not 91 <= as_of <= 3650:
            raise ValueError('截止日须在第 91 日后')
        return jsonify(execute(posted['records'], capacity, strategy, as_of=as_of, review_slots=review_slots))
    except (BadRequest, UnsupportedMediaType):
        return jsonify(code='INVALID_JSON', message='请提交 JSON 对象'), 400
    except ValueError as issue:
        return jsonify(code='INVALID_BATCH', message=str(issue)), 422


@app.get('/api/waveclerk/stages/<stage>')
def stage_detail(stage):
    mapping = {slug: index for index, (slug, _) in enumerate(MODULES)}
    if stage not in mapping:
        return jsonify(code='UNKNOWN_STAGE', message='未找到业务环节'), 404
    try:
        raw = request.args.get('capacity', '12')
        if not re.fullmatch(r'[0-9]{1,2}', raw):
            raise ValueError('额度应是 1 到 60 的整数')
        slot_raw = request.args.get('review_slots', '6')
        if not re.fullmatch(r'[0-9]{1,2}', slot_raw):
            raise ValueError('复核名额应是 1 到 60 的整数')
        capacity, strategy, review_slots = validate_parameters(
            int(raw), request.args.get('strategy', 'balanced'), int(slot_raw))
    except ValueError as issue:
        return jsonify(code='INVALID_BATCH', message=str(issue)), 422
    result = sample(capacity, strategy, review_slots)
    return jsonify(run_id=result['run_id'], **result['sections'][mapping[stage]])


@app.errorhandler(RequestEntityTooLarge)
def rejected_size(_issue):
    return jsonify(code='PAYLOAD_TOO_LARGE', message='单据批次超过 1.5 MB'), 413


def main():
    parser = ArgumentParser(description=DISPLAY['title'])
    commands = parser.add_subparsers(dest='command', required=True)
    runner = commands.add_parser('evaluate', help='复算一个班次，并输出处置单与审计证据')
    runner.add_argument('--capacity', type=int, default=12)
    runner.add_argument('--strategy', choices=('balanced', 'focus'), default='balanced')
    runner.add_argument('--review-slots', type=int, default=6, dest='review_slots')
    runner.add_argument('--input', type=Path)
    runner.add_argument('--output', type=Path)
    server = commands.add_parser('serve', help='打开本地工作台')
    server.add_argument('--port', type=int, default=8000)
    args = parser.parse_args()
    if args.command == 'serve':
        from waitress import serve
        sample()
        serve(app, host='0.0.0.0', port=args.port, threads=4)
        return
    try:
        capacity, strategy, review_slots = validate_parameters(
            args.capacity, args.strategy, args.review_slots)
        if args.input:
            custom = open_fixture(args.input)
            result = execute(custom['records'], capacity, strategy,
                             as_of=custom.get('as_of', 96), review_slots=review_slots)
        else:
            result = sample(capacity, strategy, review_slots)
    except (ValueError, OSError) as issue:
        parser.error(str(issue))
    output = json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False) + '\n'
    if args.output:
        args.output.write_text(output, encoding='utf-8')
    else:
        print(output, end='')


if __name__ == '__main__':
    main()
