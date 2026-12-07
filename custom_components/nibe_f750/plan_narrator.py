"""Run Liquid AI in a bounded subprocess and keep its download out of HA stores."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import sys
from urllib.request import urlopen

MODEL_NAME = 'LFM2.5-350M-QAD-Q4_0.gguf'
MODEL_URL = ('https://huggingface.co/LiquidAI/LFM2.5-350M-GGUF/resolve/1f086dc/' + MODEL_NAME)
MODEL_SIZE = 219_312_832
MODEL_SHA256 = '3d10b6ab8fc91a919534b9558e266255aca0bbc7f6d015963599aa9e74e05b1d'


def verified_copy(source, destination=None):
    digest = hashlib.sha256()
    size = 0
    while chunk := source.read(1024 * 1024):
        size += len(chunk)
        if size > MODEL_SIZE:
            return False
        digest.update(chunk)
        if destination is not None:
            destination.write(chunk)
    return size == MODEL_SIZE and digest.hexdigest() == MODEL_SHA256


def prepare_model(path):
    if path.is_file() and path.stat().st_size == MODEL_SIZE:
        with path.open('rb') as current:
            if verified_copy(current):
                return
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_suffix('.partial')
    try:
        with urlopen(MODEL_URL, timeout=30) as source, partial.open('wb') as destination:
            if not verified_copy(source, destination):
                raise ValueError('Liquid model size or checksum does not match the published weights')
        partial.replace(path)
    finally:
        partial.unlink(missing_ok=True)


def grammar_for(story):
    # Liquid chooses the greeting, phrasing and supporting details of the strategy.
    routes = [' " " '.join(f'topic-{key}' for key in route) for route in story['routes']]
    rules = ['root ::= ' + ' | '.join(routes)]
    for key, choices in story['topics'].items():
        quoted = ' | '.join(json.dumps(choice, ensure_ascii=False) for choice in choices)
        rules.append(f'topic-{key} ::= {quoted}')
    return '\n'.join(rules)


def narrate(path, story):
    from llama_cpp import Llama, LlamaGrammar

    model = Llama(model_path=str(path), n_ctx=1024, n_batch=128, n_threads=1,
                  n_threads_batch=1, use_mmap=True, verbose=False)
    grammar = LlamaGrammar.from_string(grammar_for(story), verbose=False)
    evidence = '\n'.join(f'- {choices[0]}' for choices in story['topics'].values())
    reply = model.create_chat_completion(messages=[
        {'role': 'system', 'content': 'Talk like a friendly heat pump giving a personal update to the person you keep warm. '
                                     'Open with a greeting, then explain my strategy for warming the house and why I chose it. '
                                     'Speak casually in first person. Give a rounded picture of electricity prices and how they move. '
                                     'Include enough supporting detail for the update to feel complete. '
                                     'Think in parts of a day. Use the permitted wording.'},
        {'role': 'user', 'content': 'How are things looking, and what’s your plan?\n\n' + evidence},
    ], grammar=grammar, max_tokens=256, temperature=.7)
    return reply['choices'][0]['message']['content']


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('action', choices=('prepare', 'narrate'))
    parser.add_argument('model', type=Path)
    args = parser.parse_args()
    if hasattr(os, 'nice'):
        os.nice(10)
    if args.action == 'prepare':
        prepare_model(args.model)
    else:
        print(json.dumps(narrate(args.model, json.load(sys.stdin))))


if __name__ == '__main__':
    main()
