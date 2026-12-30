"""Live adapters for the experimental controller; no legacy database access."""
import media_support
import model_responses
from collections import Counter
import re

WHISPER_MODEL = 'mlx-community/whisper-large-v3-mlx'
TEXT_MODEL = 'ministral-3-14b-instruct-2512'

def transcribe(source, model=WHISPER_MODEL):
    samples = media_support.audio_samples(source)
    if samples is None:
        return 'No audio stream detected; no transcript available.'
    import mlx_whisper
    result = mlx_whisper.transcribe(samples, path_or_hf_repo=model, language='en')
    segments = result.get('segments', [])
    if not segments:
        return 'No transcript segments returned; audio requires review.'
    normalized = [' '.join(s.get('text','').casefold().split()) for s in segments if s.get('text','').strip()]
    repeated = any(v >= 4 for v in Counter(normalized).values())
    for text in normalized:
        words = re.findall(r"[^\W_]+(?:['’][^\W_]+)?", text)
        repeated |= any(words[i:i+n] * 4 == words[i:i+4*n] for n in range(1,min(12,len(words)//4)+1) for i in range(len(words)-4*n+1))
    lines = ['MACHINE TRANSCRIPT — UNREVIEWED', f'Model: {model}']
    if repeated: lines.append('WARNING: Repeated phrases detected; review audio for possible transcription errors.')
    lines += [f"[{float(s['start']):.2f}–{float(s['end']):.2f}s] {s.get('text','').strip()}" for s in segments]
    return '\n'.join(lines)

def ask(instruction, content, api=None, model=TEXT_MODEL, *, max_tokens=None):
    payload={'model':model,'temperature':0.1,'messages':[{'role':'system','content':instruction},{'role':'user','content':content}]}
    if max_tokens is not None: payload['max_tokens'] = max_tokens
    return model_responses.complete(api, payload, "text")


def summarize(frames, transcript, api=None, model=TEXT_MODEL):
    # Chronological chunks bound request size. Stage-level checkpointing remains
    # in the controller; interrupted summaries restart from their first chunk.
    instruction=('Summarize this portion for an archive index. Preserve timestamps, uncertainty and distinctive content. '
                 'Frame descriptions and transcript are unverified. Keep visual observations separate from audio claims. Do not invent context.')
    sections=[]
    for label, content in [('VISUAL FRAME DESCRIPTIONS', frames), ('MACHINE TRANSCRIPT', transcript)]:
        for start in range(0,len(content),8000):
            sections.append(label + ':\n' + ask(instruction,content[start:start+8000],api,model))
    for level in range(10):
        combined='\n\n'.join(sections)
        if len(combined) <= 12000: break
        reduced=[ask(instruction,combined[i:i+8000],api,model) for i in range(0,len(combined),8000)]
        if len('\n\n'.join(reduced)) >= len(combined): raise ValueError('Summary reduction did not shrink')
        sections=reduced
    else: raise ValueError('Summary reduction did not converge')
    return ask('Create a concise preliminary archive description. Separate visual observations and audio claims. Preserve uncertainty, identify topics, and do not invent facts.', '\n\n'.join(sections),api,model)
