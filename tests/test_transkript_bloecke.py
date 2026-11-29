import unittest
from transkript_bloecke import bloecke, text_verteilen


def segment(i,text,words,start=0,end=10):
    return {'id':i,'text':text,'original':text,'words':words,'start':start,'end':end,'speaker':'s1','korrigiert':False}


class BloeckeTest(unittest.TestCase):
    def test_same_name_merges_different_ids_and_splits_at_switch(self):
        text='Hallo dort und Ben hier'
        words=[{'word':w,'start':t,'end':t+.5,'char_start':a,'char_end':a+len(w)}
               for w,t,a in [('Hallo',1,0),('dort',2,6),('und',3,11),('Ben',6,15),('hier',7,19)]]
        areas=[{'start':0,'end':2.5,'speaker':'s1'},{'start':2.5,'end':5,'speaker':'s2'},
               {'start':5,'end':10,'speaker':'s3'}]
        result=bloecke([segment(0,text,words)],areas,{'s1':'Nico','s2':'Nico','s3':'Ben'},10)
        self.assertEqual([b['text'] for b in result],['Hallo dort und','Ben hier'])
        self.assertEqual([b['start'] for b in result],[1,6])
        self.assertEqual(result[0]['speaker_ids'],['s1','s2'])
        for b in result:
            for w in b['words']:
                self.assertEqual(b['text'][w['char_start']:w['char_end']],w['word'])
        edits=text_verteilen(result[0],'Hallo Nico', [segment(0,text,words)])
        self.assertEqual(edits[0][2],'Hallo Nico Ben hier')

    def test_edit_merged_block_keeps_other_speaker_and_distributes_words(self):
        segs=[segment(0,'Hallo Welt',[],0,2),segment(1,'weiter reden',[],2,4),segment(2,'Andere Person',[],4,6)]
        areas=[{'start':0,'end':4,'speaker':'s1'},{'start':4,'end':6,'speaker':'s2'}]
        bs=bloecke(segs,areas,{'s1':'Nico','s2':'Ben'},6)
        self.assertEqual(len(bs),2)
        edits=text_verteilen(bs[0],'Hallo liebe Welt weiter reden!',segs)
        self.assertEqual(' '.join(e[2] for e in edits),'Hallo liebe Welt weiter reden!')
        self.assertNotIn(2,[e[0] for e in edits])
        self.assertEqual([e[2] for e in text_verteilen(bs[0],'',segs)],['',''])

    def test_empty_text_is_hidden_and_invalid_times_are_not_fabricated(self):
        bs=bloecke([segment(0,'',[]),segment(1,'Kein Anker',[],100,120)],[],{},10)
        self.assertEqual(len(bs),1)
        self.assertIsNone(bs[0]['playback_start'])
        self.assertEqual(bs[0]['words'],[])

    def test_real_word_anchor_wins_over_old_segment_start(self):
        segs=[segment(0,'Nicht erkannt',[],0,3),segment(1,'Hallo',[{'word':'Hallo','start':50,'end':51,'char_start':0,'char_end':5}],3,7)]
        bs=bloecke(segs,[{'start':0,'end':60,'speaker':'s1'}],{'s1':'Nico'},60)
        self.assertEqual(len(bs),1)
        self.assertEqual(bs[0]['playback_start'],50)


class SprechergrenzenTest(unittest.TestCase):
    def test_korrektur_verschiebt_keine_sprechergrenze(self):
        text='Hallo dort Guten Morgen'
        words=[{'word':w,'start':t,'end':t+.5,'char_start':a,'char_end':a+len(w)}
               for w,t,a in [('Hallo',1,0),('dort',2,6),('Guten',6,11),('Morgen',7,17)]]
        areas=[{'start':0,'end':5,'speaker':'A'},{'start':5,'end':10,'speaker':'B'}]
        bs=bloecke([segment(0,text,words)],areas,{},10)
        self.assertEqual([b['text'] for b in bs],['Hallo dort','Guten Morgen'])
        [(_,_,neu)]=text_verteilen(bs[0],'Servus zusammen',[segment(0,text,words)])
        self.assertEqual(neu,'Servus zusammen Guten Morgen')
        # Nach der Korrektur passen nur noch die Anker von B.
        korrigiert={**segment(0,neu,[{**w,'char_start':w['char_start']+5,'char_end':w['char_end']+5} for w in words[2:]]),
                    'original':text,'korrigiert':True}
        bs=bloecke([korrigiert],areas,{},10,{0:words})
        self.assertEqual([(b['text'],b['speaker_ids']) for b in bs],[('Servus zusammen',['A']),('Guten Morgen',['B'])])
        # Ganz gelöschter Text von A: B behält seinen Abschnitt.
        leer={**segment(0,'Guten Morgen',[{**w,'char_start':w['char_start']-11,'char_end':w['char_end']-11} for w in words[2:]]),
              'original':text,'korrigiert':True}
        self.assertEqual([b['speaker_ids'] for b in bloecke([leer],areas,{},10,{0:words})],[['B']])

    def test_grosser_mehrteiliger_block_bleibt_schnell_und_korrekt(self):
        import time
        segs=[segment(0,' '.join(['ja']*15000),[],0,2),segment(1,' '.join(['ja']*15000),[],2,4)]
        bs=bloecke(segs,[{'start':0,'end':4,'speaker':'s1'}],{'s1':'Nico'},4)
        self.assertEqual(len(bs[0]['parts']),2)
        start=time.monotonic()
        edits=text_verteilen(bs[0],'nein '+bs[0]['text']+' doch',segs)
        self.assertLess(time.monotonic()-start,2)
        self.assertEqual(' '.join(e[2] for e in edits),'nein '+bs[0]['text']+' doch')

    def test_einteiliger_block_ohne_diff(self):
        s=segment(0,'  Vorher Text ',[])
        bs=bloecke([s],[],{},10)
        self.assertEqual(text_verteilen(bs[0],'\nNeu\nText  ',[s]),[(0,'  Vorher Text ','  Neu\nText ')])
