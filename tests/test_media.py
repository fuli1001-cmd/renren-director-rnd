"""Real FFmpeg tests, no account, network or generated-media vendor."""
import hashlib
import math
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
import wave

from renren import audio, media
from renren.errors import Problem


def encode(root, args):
    subprocess.run(['ffmpeg','-nostdin','-loglevel','error','-y','-filter_threads','1',*args],
                   cwd=root, check=True, timeout=40)


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def audio_packets(path):
    return subprocess.check_output(['ffmpeg','-loglevel','error','-i',str(path),
                                    '-map','0:a','-c','copy','-f','adts','pipe:1'],timeout=30)


@unittest.skipUnless(all(shutil.which(t) for t in ('ffmpeg','ffprobe','fc-list')),
                     'Install FFmpeg, ffprobe and fontconfig')
class Media(unittest.TestCase):

    def setUp(self):
        self.work = tempfile.TemporaryDirectory(prefix="人人导演 ' +, ")
        self.addCleanup(self.work.cleanup)
        self.root = Path(self.work.name)

    def tone(self, name='tone.wav', duration=320):
        with wave.open(str(self.root/name), 'wb') as f:
            f.setparams((1,2,16000,0,'NONE','NONE'))
            data = [int(7000*math.sin(2*math.pi*500*i/16000)) for i in range(16*duration)]
            f.writeframes(struct.pack(f"<{len(data)}h",*data))
        return {'id':'fx','path':name,'sha256':digest(self.root/name),'kind':'music',
                'tags':['夜晚','安静'],'duration_ms':duration,'license':'测试录制',
                'source':'本机正弦波','reviewed':True,'version':'1'}

    def shot(self, name='一', duration=1000):
        return {'id':name,'description':r'钥匙落在门口。{\an9} \N', 'duration_ms':duration,
                'lines':[dict(speaker='小乔',text='等等，你的钥匙。',start_ms=110,end_ms=750)]}

    def fixture(self, color, audio_expr, duration='1.054', video_len='1'):
        name = f"{color}.mp4"
        encode(self.root, ['-f','lavfi','-i',f'color=c={color}:r=24:s=160x90:d={video_len}',
                           '-f','lavfi','-i',f'aevalsrc={audio_expr}:s=48000:d={duration}',
                           '-c:v','libx264','-threads','1','-c:a','aac',name])
        return dict(path=name,id=color,sha256=digest(self.root/name),in_ms=0,out_ms=1000)

    def test_animated_preview_portrait_observations_timing_and_remux(self):
        self.assertTrue(media.preflight())
        root = self.root
        shot = self.shot()
        prev = media.animatic(root,[shot,self.shot('二')],"9:16")
        self.assertEqual(media.probe(root,prev['path'])['duration_ms'],2000)
        movie = media.synthetic(root,shot,'9:16')
        clip = dict(movie,id='X',in_ms=0,out_ms=1000)
        result = media.finish(root,[clip],'9:16',[],mock=True)
        self.assertTrue(result['report']['mock'])
        self.assertIsNone(result['srt'])
        self.assertTrue((root/result['thumb']).is_file())
        self.assertEqual(digest(root/result['video']),result['sha256'])
        observed = media.observe(root,result['video'])
        self.assertEqual((observed["measurements"]["width"],observed["measurements"]["height"]),
                         (720,1280))
        self.assertGreater(max(row["change"] or 0 for row in observed["measurements"]["frames"]),0)
        with wave.open(str(root/observed['audio']),'rb') as wav:
            self.assertEqual(wav.getparams()[:4],(1,2,16000,16000))
        ref = media.excerpt(root,result['video'],100,800)
        window = {"speaker":"红","visible":True,"start_ms":100,"end_ms":800}
        evidence = media.speech_evidence(root,result['video'],[
            window,dict(window,reference=ref['path'],regions=[
                dict(time_ms=t,x=.14,y=.12,w=.56,h=.38) for t in range(100,801,100)])])
        self.assertIn('mouth_motion',evidence[0]['missing'])
        self.assertIn('reference',evidence[0]['missing'])
        self.assertGreater(len(evidence[1]['mouth_motion']),10)
        self.assertAlmostEqual(evidence[1]['timbre']['similarity'],1,places=2)
        subs = [{'start_ms':100,'end_ms':770,'text':'等等，你的钥匙。'}]
        film = media.burn(root,result,subs)
        self.assertEqual(audio_packets(root/result['video']),audio_packets(root/film['video']))
        self.assertIn("00:00:00,100 --> 00:00:00,770\n等等，你的钥匙。",
                      (root/film['srt']).read_text(encoding='utf8'))
        self.assertNotEqual(result['sha256'],film['sha256'])
        def caption_pixels(video, t):
            area = subprocess.check_output(["ffmpeg","-loglevel","error","-ss",str(t),
                       "-i",str(root/video),"-vf","crop=650:180:35:960,format=gray",
                       "-frames:v","1","-threads","1","-f","rawvideo","pipe:1"],timeout=15)
            return sum(v>170 for v in area)
        # Visible bright subtitle strokes in the actual lower safe region only during the cue.
        self.assertLess(caption_pixels(result['video'],0.5),10)
        self.assertGreater(caption_pixels(film['video'],0.5),150)
        self.assertLess(caption_pixels(film['video'],0.92),10)
        burned_audio = media.observe(root,film['video'],times_ms=[0])['audio']
        self.assertEqual(digest(root/burned_audio),digest(root/observed['audio']))
        self.assertEqual(film['report']['caption_count'],1)
        self.assertTrue(media.probe(root,film['video'])['mock'])
        with self.assertRaises(Problem):
            media.finish(root,[clip],"9:16",[],mock=False)

    def test_six_audio_tails_do_not_accumulate_and_true_prelap_is_audible(self):
        # 6 x 1s clips with a genuine +54ms tail. Shot three starts sounding
        # at 1.75s, before the screen changes at 2.0s.
        root=self.root
        quiet = self.fixture('black','0')
        voice = self.fixture('white','0.18*sin(2*PI*660*t)')
        self.assertGreater(media.probe(root,voice['path'])['duration_ms'],1045)
        cuts = [dict(quiet,out_ms=1054),quiet,dict(voice,audio_offset_ms=-250),quiet,quiet,voice]
        result = media.finish(root,cuts,'16:9',[])
        self.assertEqual(result['duration_ms'],6000)
        report = result['report']
        self.assertEqual(report['format']['frames_count'],144)
        self.assertEqual(report['format']['width'],1280)
        self.assertEqual([c['start_ms'] for c in report['timeline']],list(range(0,6000,1000)))
        self.assertEqual(report['timeline'][2]['audio_start_ms'],1750)
        self.assertEqual(report['timeline'][2]['audio_end_ms'],2750)
        obs = media.observe(root,result['video'],times_ms=[1666,1750,1990,2300,3000,4950,5000])
        self.assertEqual([r['time_ms'] for r in obs['frames']],[1667,1750,2000,2333,3000,4958,5000])
        light = [r['luma'] > 150 for r in obs['measurements']['frames']]
        self.assertEqual(light,[False,False,True,True,False,False,True])
        sound = [r['time_ms'] for r in obs['measurements']['voice_activity'] if r["rms_dbfs"]>-35]
        self.assertLessEqual(abs(min(sound)-1750),20)
        self.assertNotIn(2850//20*20,sound)
        self.assertIn(5040,sound)
        last = media.observe(root,result["video"],times_ms=[4950,5000],picture_only=True)
        self.assertEqual([r['time_ms'] for r in last['frames']],[4958,5000])
        self.assertIsNone(last["audio"])
        late = media.speech_evidence(root,result['video'],[{
            "speaker":"参考","start_ms":4700,"end_ms":5800,"visible":False}])[0]
        onset = next(e["time_ms"] for e in late["voice_activity"] if e["value"]>.4)
        self.assertLessEqual(abs(onset-5000),20)
        self.assertLessEqual(report["loudness"]["after"]["true_peak_dbtp"],-1)
        self.assertLess(abs(report['loudness']['after']['integrated_lufs']+16),1)

    def test_music_manifest_loop_ducking_cuts_and_subtitles(self):
        root = self.root
        cue = self.tone()
        chosen = audio.select_asset([cue],'music',['安静'])
        extras = [dict(chosen,start_ms=0,end_ms=1500,loop=True,fade_ms=40)]
        c = self.fixture('blue','0')
        subs = [dict(start_ms=440,end_ms=950,text='声音应该降低。',position='top')]
        film = media.finish(root,[dict(c,in_ms=250,brightness=.06),dict(c,out_ms=750)],
                            '16:9',subs,extras=extras)
        self.assertEqual(film["duration_ms"],1500)
        track = film["report"]["extras"][0]
        self.assertTrue(track["loop"])
        self.assertEqual(track["ducking_ms"],[[440,950]])
        self.assertEqual(track["license"],cue["license"])
        levels = media.observe(root,film['video'])["measurements"]["voice_activity"]
        level = {x["time_ms"]:x["rms_dbfs"] for x in levels}
        self.assertGreater(level[200]-level[600],8)
        self.assertGreater(level[1200]-level[600],8)
        for change in (dict(license=''),dict(reviewed=False),dict(duration_ms=999),
                       dict(sha256='0'*64)):
            with self.subTest(change=change), self.assertRaises(Problem):
                media.finish(root,[c,c],"16:9",[],extras=[dict(extras[0],**change)])

    def test_path_hash_bad_inputs_and_temp_cleanup(self):
        root = self.root
        item = self.tone()
        (root/'link').symlink_to('tone.wav')
        for bad in ('https://example.org/no','/etc/passwd','a/../b','link','file:tone.wav'):
            with self.assertRaises(Problem):
                media.probe(root,bad)
        clip = self.fixture("green","0")
        for patch in ({'sha256':'x'},{'in_ms':9999},{'out_ms':-1},{'brightness':'0;amovie=test'},
                      {'gain_db':float('nan')},{'audio_offset_ms':-20}):
            with self.assertRaises(Problem):
                media.finish(root,[dict(clip,**patch)],"16:9",[])
        sub = dict(start_ms=0,end_ms=800,text='测试')
        for more in (dict(sub,start_ms=-10),dict(sub,start_ms=670),dict(sub,end_ms=1010)):
            with self.assertRaises(Problem):
                media.finish(root,[clip],"16:9",[sub,more])
        self.assertEqual(list(root.glob(".working-*")),[])

    def test_delayed_native_audio_remains_on_presentation_timeline(self):
        root=self.root
        encode(root,['-f','lavfi','-i','color=c=red:r=24:s=160x90:d=1',
                     '-itsoffset','0.35','-f','lavfi','-i','sine=frequency=900:duration=0.65',
                     '-c:v','libx264','-threads','1','-c:a','aac','late.mp4'])
        p = media.probe(root,'late.mp4')
        self.assertGreater(p["audio_start_ms"],300)
        clip = dict(id="late",path="late.mp4",sha256=digest(root/'late.mp4'),in_ms=0,out_ms=1000)
        edit = media.finish(root,[clip],'16:9',[])
        for path in ('late.mp4',edit['video']):
            rows = media.observe(root,path)["measurements"]["voice_activity"]
            first = next(x['time_ms'] for x in rows if x['rms_dbfs']>-40)
            self.assertLessEqual(abs(first-350),20)

    def test_soundless_source_and_audible_tail_over_reaction(self):
        root=self.root
        encode(root,['-f','lavfi','-i','color=c=red:r=24:s=160x90:d=1',
                     '-an','-c:v','libx264','-threads','1','mute.mp4'])
        self.assertIsNone(media.observe(root,'mute.mp4')['audio'])
        mute = dict(id="mute",path="mute.mp4",sha256=digest(root/'mute.mp4'),in_ms=0,out_ms=1000)
        speech = self.fixture('white','0.22*sin(2*PI*660*t)',duration='1.25')
        shot = dict(speech,audio_out_ms=1250)
        extra = dict(self.tone(duration=300),kind='tts',start_ms=1600,end_ms=1900)
        film = media.finish(root,[shot,mute],"16:9",[],extras=[extra])
        report = film["report"]
        self.assertEqual(report['timeline'][0]['audio_end_ms'],1250)
        self.assertIsNone(report['timeline'][1]['audio_start_ms'])
        rows = media.observe(root,film["video"])["measurements"]["voice_activity"]
        levels={row["time_ms"]:row["rms_dbfs"] for row in rows}
        self.assertGreater(levels[1100],-35)
        self.assertLess(levels[1400],-70)
        self.assertGreater(levels[1700],-35)

    def test_opposite_channels_not_confused_with_real_silence(self):
        clip = self.fixture('pink','0.4*sin(2*PI*500*t)|-0.4*sin(2*PI*500*t)')
        observed = media.observe(self.root,clip['path'])
        field = observed['measurements']['sound_field']
        self.assertTrue(field[2]['cancellation'])
        self.assertGreater(field[2]['left_dbfs'],-20)
        self.assertLess(field[2]['mono_dbfs'],-40)

