"""Merge overlapping ASR chunks on the unchanged original audio time axis."""
from wortzeiten import gueltige_woerter, naht_woerter


def abschnitt(result, offset, start, end, duration, bisher=None):
    """bisher: already accepted absolute words of the previous chunks. When given, the
    seam is reconciled against them (no duplicates, no words lost on both sides)
    instead of an independent midpoint check."""
    raw=result.get('segments') or []
    oben=bool(result.get('words'))
    words=gueltige_woerter(result.get('words') or [w for s in raw for w in s.get('words',[])])
    if bisher is None:
        eigen={i for i,w in enumerate(words) if start<=(w['start']+w['end'])/2+offset<end}
    else:
        kandidaten=[{'start':w['start']+offset,'end':w['end']+offset,'_i':i} for i,w in enumerate(words)]
        eigen={w['_i'] for w in naht_woerter(bisher,kandidaten,start,end)}
    segments=[];kept=[];seen=set()
    for s in raw:
        if s.get('no_speech_prob',0)>.85 and s.get('avg_logprob',0)<-.6:continue
        a,b=float(s['start'])+offset,float(s['end'])+offset
        # Does this segment have valid word times at all (top-level words by time,
        # otherwise its own words)? Only segments without any use the midpoint fallback.
        if oben:
            hat_woerter=any(a<=(w['start']+w['end'])/2+offset<b for w in words)
        else:
            hat_woerter=bool(gueltige_woerter(s.get('words') or []))
        owned=[]
        for i,w in enumerate(words):
            midpoint=(w['start']+w['end'])/2+offset
            if a<=midpoint<b and i in eigen:
                absolute={**w,'start':max(0,round(w['start']+offset,3)),
                          'end':min(duration,round(w['end']+offset,3))}
                key=(absolute['word'],absolute['start'],absolute['end'])
                if key not in seen and absolute['start']<absolute['end']:
                    seen.add(key);owned.append(absolute);kept.append(absolute)
        if owned:
            # Derive this chunk's text from the words it owns. Never keep a whole
            # segment twice or drop its boundary words based on a segment midpoint.
            segments.append({'start':owned[0]['start'],'end':owned[-1]['end'],
                             'text':' '.join(w['word'].strip() for w in owned)})
        elif not hat_woerter and start<=(a+b)/2<end and s.get('text','').strip() and max(0,a)<min(duration,b):
            segments.append({'start':max(0,a),'end':min(duration,b),'text':s['text'].strip()})
    return segments,gueltige_woerter(kept,duration)
