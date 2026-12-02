"""New dynamic records retain the existing model and encrypted original format."""
from copy import deepcopy
from hashlib import sha256
from datetime import datetime, timedelta
from io import BytesIO
import importlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

from race_ai import keirin_nationwide_auto_generator as model
from race_ai import keirin_nationwide_auto_storage as storage
from race_ai import keirin_form_fall_shadow as shadow
from tests.test_keirin_official_nationwide_extension import NationwideExtensionTests
from tests.test_keirin_official_canary_join import fixture


class NationwideRecordTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import rsa
        key=rsa.generate_private_key(public_exponent=65537,key_size=3072)
        cls.private=key.private_bytes(serialization.Encoding.PEM,serialization.PrivateFormat.PKCS8,serialization.NoEncryption())
        cls.public=key.public_key().public_bytes(serialization.Encoding.PEM,serialization.PublicFormat.SubjectPublicKeyInfo)
        cls.pin=sha256(key.public_key().public_bytes(serialization.Encoding.DER,serialization.PublicFormat.SubjectPublicKeyInfo)).hexdigest()

    def setUp(self):
        pin=patch.object(storage,'PINNED_OWNER_SPKI_SHA256',self.pin);pin.start();self.addCleanup(pin.stop)

    def api(self): return importlib.import_module('race_ai.keirin_official_nationwide_records')

    def payload(self, folder, conditioned=True, *, with_confidence=False):
        from race_ai import keirin_official_nationwide_extension as ext
        from race_ai.keirin_official_nationwide_sources import build_condition_candidate
        args=NationwideExtensionTests().baseline_arguments();at=args.pop('now')
        snapshot=ext.build_baseline_candidate(**args,now=at)['snapshot']
        baseline=model.generate_A_B(snapshot,generated_at=at.isoformat())
        root=Path(folder);root.chmod(0o700)
        base_path=root/'original.sealed.json'
        metadata={}
        sealed_at=at.isoformat()
        if with_confidence:
            from race_ai import keirin_confidence as confidence
            metadata['confidence_assessment']=confidence.assess_baseline(snapshot,baseline,assessed_at=at.isoformat())
            sealed_at=(at+timedelta(seconds=5)).isoformat()
        base=storage.seal_once(snapshot=snapshot,prediction=baseline,public_key_pem=self.public,
            path=base_path,sealed_at=sealed_at,**metadata)
        registry=NationwideExtensionTests().registry();rid=snapshot['race_id'];registry['registered_race_ids']=[rid]
        cohort=self.api().cohort(registry)
        payload=dict(schema=self.api().PRE_SCHEMA,day_jst=registry['event_day'],race_id=rid,
            producer_run_id='123456789',producer_commit='a'*40,cohort=cohort,cohort_sha256=model.digest(cohort),
            snapshot=snapshot,baseline=baseline,baseline_sealed_at=sealed_at,
            baseline_cipher_sha256=base['cipher_sha256'],baseline_arguments=args,
            conditioned=None,supplement=None,conditioned_cipher_sha256=None,conditioned_sealed_at=None,
            history_manifest=None,source_bytes_by_sha={},identity_proof=None,availability=None,
            condition_state='NO_CONDITIONED_ORIGINAL')
        payload.update(metadata)
        raw_conditioned=None
        if conditioned:
            captured=fixture()
            joined=build_condition_candidate(snapshot=snapshot,card_arguments=args['card_arguments'],
                prediction_source=args['prediction_source'],prediction_scripts=args['prediction_scripts'],
                history_manifest=captured['history_manifest'],source_bytes_by_sha=captured['source_bytes_by_sha'],now=at)
            adjusted=shadow.generate_shadow(snapshot,joined['supplement'],baseline=baseline,generated_at=at.isoformat())
            path=root/'original.form.sealed.json'
            sealed=shadow.seal_shadow_once(snapshot=snapshot,supplement=joined['supplement'],shadow=adjusted,
                public_key_pem=self.public,path=path,sealed_at=at.isoformat())
            payload.update(conditioned=adjusted,supplement=joined['supplement'],
                conditioned_cipher_sha256=sealed['file_sha256'],conditioned_sealed_at=at.isoformat(),
                history_manifest=captured['history_manifest'],source_bytes_by_sha=captured['source_bytes_by_sha'],
                identity_proof=joined['identity_proof'],availability=joined['availability'],
                condition_state='CONDITIONED_ARCHIVED_AWAITING_READBACK')
            raw_conditioned=path.read_bytes()
        return payload,base_path.read_bytes(),raw_conditioned

    def test_dynamic_original_replay_authenticates_same_four_arms_and_real_input_shapes(self):
        with tempfile.TemporaryDirectory() as folder:
            payload,raw,conditioned=self.payload(folder)
            result=self.api().replay_original(payload=payload,raw_baseline=raw,raw_conditioned=conditioned,owner_private_pem=self.private)
            self.assertEqual(result['baseline'],payload['baseline'])
            self.assertEqual(result['conditioned'],payload['conditioned'])
            self.assertEqual(result['snapshot'],payload['snapshot'])

    def test_confidence_survives_replay_only_when_source_bundle_matches_the_cipher(self):
        from race_ai import keirin_confidence as confidence
        with tempfile.TemporaryDirectory() as folder:
            payload,raw,_=self.payload(folder,False,with_confidence=True)
            with patch.object(confidence,'assess_baseline',side_effect=AssertionError('no reassessment')):
                result=self.api().replay_original(payload=payload,raw_baseline=raw,
                    raw_conditioned=None,owner_private_pem=self.private)
            self.assertEqual(result.get('confidence_assessment'),payload['confidence_assessment'])
            self.assertEqual(result['baseline'],payload['baseline'])
            changed_time=(model.when(payload['baseline']['generated_at'])+timedelta(seconds=1)).isoformat()
            another=confidence.assess_baseline(payload['snapshot'],payload['baseline'],assessed_at=changed_time)
            confidence.checked_assessment(another,snapshot=payload['snapshot'],baseline=payload['baseline'],
                sealed_at=payload['baseline_sealed_at'])
            with self.assertRaisesRegex(ValueError,'CONFIDENCE_SOURCE_CIPHER_MISMATCH'):
                self.api().replay_original(payload=dict(payload,confidence_assessment=another),raw_baseline=raw,
                    raw_conditioned=None,owner_private_pem=self.private)
            for change in (lambda p:p.pop('confidence_assessment'),
                    lambda p:p['confidence_assessment'].__setitem__('source_prediction_sha256','f'*64),
                    lambda p:p['confidence_assessment'].__setitem__('extra',True)):
                bad=deepcopy(payload);change(bad)
                with self.assertRaises(ValueError):
                    self.api().replay_original(payload=bad,raw_baseline=raw,
                        raw_conditioned=None,owner_private_pem=self.private)

    def test_legacy_original_cannot_acquire_a_new_source_bundle_assessment(self):
        from race_ai import keirin_confidence as confidence
        with tempfile.TemporaryDirectory() as folder:
            payload,raw,_=self.payload(folder,False)
            payload['confidence_assessment']=confidence.assess_baseline(payload['snapshot'],payload['baseline'],
                assessed_at=payload['baseline']['generated_at'])
            with self.assertRaises(ValueError):
                self.api().replay_original(payload=payload,raw_baseline=raw,
                    raw_conditioned=None,owner_private_pem=self.private)

    def test_missing_or_corrupt_condition_does_not_remove_authenticated_baseline(self):
        with tempfile.TemporaryDirectory() as folder:
            payload,raw,conditioned=self.payload(folder)
            for value in (None,b'corrupt'):
                result=self.api().replay_original(payload=payload,raw_baseline=raw,raw_conditioned=value,owner_private_pem=self.private)
                self.assertEqual(result['baseline'],payload['baseline'])
                self.assertIsNone(result['conditioned'])
                self.assertEqual(result['condition_state'],'CONDITIONED_ARCHIVE_UNVERIFIED')

    def test_source_change_or_wrong_key_cannot_admit_baseline(self):
        with tempfile.TemporaryDirectory() as folder:
            payload,raw,conditioned=self.payload(folder,False)
            bad=deepcopy(payload);bad['baseline_arguments']['profile_sources'][0]['raw_bytes']+=b'changed'
            with self.assertRaises(ValueError): self.api().replay_original(payload=bad,raw_baseline=raw,raw_conditioned=None,owner_private_pem=self.private)
            with self.assertRaises(ValueError): self.api().replay_original(payload=payload,raw_baseline=raw,raw_conditioned=None,owner_private_pem=b'invalid')

    def test_reindexed_result_cipher_cannot_change_its_race_or_writer(self):
        from race_ai import keirin_official_run_history as history
        from race_ai import keirin_nationwide_cipher_history as archive
        api=self.api();day='2030-01-15';at=day+'T15:00:00+09:00'
        payload=dict(schema=api.RESULT_SCHEMA,day_jst=day,race_id='203001159801',
            producer_run_id='123456789',producer_commit='a'*40,safe_report={'day_jst':day})
        raw=history.seal_evidence(payload,self.public,day,at);envelope=history._checked_cipher(raw)
        meta=dict(kind='result',race_id='203001159802',producer_run_id='123456789',producer_commit='a'*40,
            evidence_sha256=envelope['evidence_plaintext_sha256'],cipher_sha256=sha256(raw).hexdigest(),observed_at=at)
        store=object.__new__(api.RecordStore);store.repo='/synthetic';store.head='a'*40;store.day=day
        store._reuse_owner_key = False
        with patch.object(archive,'read_blob_bytes',return_value=raw):
            with self.assertRaises(ValueError):store.read(meta,self.private)
            meta.update(race_id=payload['race_id'],producer_run_id='999999999')
            with self.assertRaises(ValueError):store.read(meta,self.private)

    def test_local_git_atomic_encrypted_index_readback_and_immutable_original(self):
        from tests.test_keirin_official_run_history import git
        from race_ai import keirin_nationwide_cipher_history as archive
        api=self.api();day='2030-01-15';at=day+'T14:00:00+09:00';rid='203001159801'
        with tempfile.TemporaryDirectory() as folder,patch.dict('os.environ',{
                'GITHUB_RUN_ID':'123456789','GITHUB_SHA':'a'*40}):
            root=Path(folder);origin=root/'origin.git';repo=root/'repo'
            git(root,'init','--bare','-b',archive.BRANCH,str(origin));git(root,'clone',str(origin),str(repo))
            git(repo,'config','user.name','Fixture');git(repo,'config','user.email','fixture@example.invalid')
            (repo/'README.md').write_text('synthetic existing archive\n');git(repo,'add','README.md')
            git(repo,'commit','-m','fixture');git(repo,'push','origin','HEAD:refs/heads/'+archive.BRANCH)
            payload=dict(schema=api.PRE_SCHEMA,day_jst=day,race_id=rid,
                producer_run_id='123456789',producer_commit='a'*40,
                baseline={'published_cutoff_at':day+'T15:00:00+09:00'},baseline_cipher_sha256='c'*64,
                private_source=b'PRIVATE_SOURCE_BYTES_NEVER_PUBLIC',safe_report={'day_jst':day})
            store=api.RecordStore(repo,day,synthetic_local=True)
            meta=store.append(kind='original',payload=payload,public_pem=self.public,observed_at=at,race_id=rid)
            independent=api.RecordStore(repo,day,synthetic_local=True,index_commit=store.head,
                                        reuse_owner_key=True)
            history=api.history
            with patch.object(history,'_checked_owner_private_key',wraps=history._checked_owner_private_key) as check_key:
                self.assertEqual(independent.read(meta,self.private),payload)
                self.assertEqual(independent.read(meta,self.private),payload)
                self.assertEqual(check_key.call_count,1)
                with self.assertRaisesRegex(ValueError,'EVIDENCE_OWNER_PRIVATE_PEM_INVALID'):
                    independent.read(meta,b'invalid')
                self.assertEqual(check_key.call_count,2)
                with self.assertRaisesRegex(ValueError,'EVIDENCE_RACE'):
                    independent.read(dict(meta,race_id='203001159802'),self.private)
                self.assertEqual(independent.read(meta,self.private),payload)
                self.assertEqual(check_key.call_count,2)
            before=git(origin,'rev-parse',archive.BRANCH)
            self.assertEqual(store.append(kind='original',payload=payload,public_pem=self.public,
                observed_at=at,race_id=rid),meta)
            self.assertEqual(git(origin,'rev-parse',archive.BRANCH),before)
            with self.assertRaisesRegex(ValueError,'IMMUTABLE_ORIGINAL_CHANGED'):
                store.append(kind='original',payload=dict(payload,private_source=b'changed'),
                    public_pem=self.public,observed_at=at,race_id=rid)
            self.assertEqual(git(origin,'rev-parse',archive.BRANCH),before)
            result = dict(payload, schema=api.RESULT_SCHEMA)
            exact = []
            push = archive._push_archive_files

            def advance_after_commit(repo, parent, files, message, **options):
                status, commit = push(repo, parent, files, message, **options)
                self.assertEqual(status, 0)
                exact.append(commit)
                self.assertEqual(push(repo, commit, {'concurrent.txt': b'unrelated'}, 'concurrent')[0], 0)
                return status, commit

            with patch.object(archive, '_push_archive_files', side_effect=advance_after_commit):
                stored_result = store.append(kind='result', payload=result, public_pem=self.public,
                                            observed_at=at, race_id=rid)
                self.assertEqual(store.last_append_commit, exact[0])
                self.assertNotEqual(store.head, exact[0])
                self.assertEqual(store.append(kind='result', payload=result, public_pem=self.public,
                                             observed_at=at, race_id=rid), stored_result)
                self.assertIsNone(store.last_append_commit)
                self.assertEqual(len(exact), 1)
            for path in git(repo,'ls-tree','-r','--name-only',store.head,'--',api.ROOT).splitlines():
                self.assertNotIn('PRIVATE_SOURCE_BYTES_NEVER_PUBLIC',git(repo,'show',store.head+':'+path))

    def comparison_fixture(self,folder):
        from tests.test_keirin_form_canary_origin import fixture as origin_fixture,replace_report
        from tests.test_keirin_official_sp_receipt import html
        from race_ai import keirin_official_reviewed_pdf as unit
        from race_ai import keirin_official_nationwide_sources as sources
        payload,raw,adjusted=self.payload(folder);payload['producer_run_id']='123456'
        original=self.api().replay_original(payload=payload,raw_baseline=raw,
            raw_conditioned=adjusted,owner_private_pem=self.private)
        producer,reader=origin_fixture()
        for packet,role,member in ((producer,'producer','summary.json'),(reader,'readback','keirin-git-independent.json')):
            for section in ('run','job','artifact'):
                for key,value in packet[section].items():
                    if type(value) is str:
                        packet[section][key]=value.replace('2026-11-20','2030-01-15').replace('T00:','T02:').replace('T01:','T03:')
            packet['run']['event']='schedule'
            packet['job']['name']='official-sp-capture' if role=='producer' else 'official-sp-independent-readback'
            packet['artifact']['name']=('keirin-official-sp-receipt-' if role=='producer' else 'keirin-official-sp-readback-')+'123456'
            with ZipFile(BytesIO(packet['archive_bytes'])) as z:report=json.loads(z.read(member))
            report['day_jst']=payload['day_jst']
            row=report['new_encrypted_originals' if role=='producer' else 'records'][0]
            row.update(race_id=payload['race_id'],cipher_sha256=payload['baseline_cipher_sha256'],
                conditioned_cipher_sha256=payload['conditioned_cipher_sha256'],
                baseline_prediction_sha256=payload['baseline']['prediction_sha256'],cohort_sha256=payload['cohort_sha256'])
            replace_report(packet,member,report)
        card=payload['baseline_arguments']['card_arguments']
        listing=sources.cards.receipt._embedded(sources.cards.browser_source._document(card['list_raw']))
        for group in listing['SJ0301']['kaisaiDayList']:
            for row in group['raceProgramList']:row['strRaceLnkKbn']='2'
        linked=''.join('<script src="'+path+'"></script>' for path in sources.LIST_SCRIPTS)
        list_raw=html(listing).replace(b'</body>',linked.encode()+b'</body>')
        observed='2030-01-15T13:01:00+09:00'
        listed=dict(venue_code=98,raw_bytes=list_raw,expected_sha256=sha256(list_raw).hexdigest(),
            observed_at=observed,http_status=200)
        cal=card['calendar_receipt']
        parsed=sources.cards.receipt.parse_race_list(list_raw,expected_day=payload['day_jst'],expected_venue_code=98,
            observed_at=datetime.fromisoformat(observed),expected_sha256=listed['expected_sha256'],
            calendar_receipt=dict(cal,observed_at=datetime.fromisoformat(cal['observed_at'])))
        ref=next(r for r in parsed['race_references'] if r['race_no']==1)
        starters=[dict(car=r['car'],registration_id=r['athlete_id']) for r in original['snapshot']['riders']]
        rows=[dict(syaban=str(r['car']),sensyuRegistNo=r['registration_id'],tyaku=str(r['car']),
            kojinStateItemSubData=[]) for r in starters]
        head=dict(txtEventDate='2030/01/15',selRaceNo=1,aftBetDate='203001151247',flgRaceCancel=False,flgKekkaRefund=False)
        final=dict(resultCd=0,tyakujyunDispFlg=True,haraiGakuDispFlg=True,bikouDispFlg=False,
            lastUpdateTime='2030/01/15 13:00&nbsp;更新',
            digestUrl='https://wm.st.keirin.jp/wm-keirin98/20300115-98-02-01-01-00.mp4',
            tyakujyunItemSubData=rows,haraiGakuSubData=dict(APartReturnDispFlg=False,
                RT3HaraiGakuDispItemSubData=[dict(kumiBan='1-2-3',haraiGaku='1,230',kumiDispFlg=True)]))
        raw_result=html(dict(SC0201=dict(resultCd=0,C0201data=head),SJ0326=final))
        url='https://www.hofukeirin.jp/ticket/';guide=unit.UNIT_URLS[url].encode();digest=sha256(guide).hexdigest()
        capture=dict(raw_result=raw_result,observed_at=observed,
            expected_reference=dict(source_url='https://keirin.jp/sp/race',method='POST',disp='SJ0326',
                token=ref['opaque_reference'],official_cutoff_at=original['baseline']['published_cutoff_at'],starters=starters),
            unit_evidence=dict(url=url,source_sha256=digest,observed_at='2030-01-15T13:01:01+09:00',
                verified_payout_basis_yen=100,exact_excerpt=unit.UNIT_URLS[url]),
            unit_verified_at='2030-01-15T13:01:02+09:00',payout_unit_state='VERIFIED',
            source_bytes_by_sha={digest:guide,sha256(raw_result).hexdigest():raw_result},calendar_receipt=cal,
            list_source=listed,list_scripts={path:''.join(parts).encode() for path,parts in sources.LIST_SCRIPTS.items()},
            safe_diagnostics=[])
        return original,payload,raw,adjusted,dict(producer=producer,readback=reader),capture

    def test_partial_archive_replay_needs_conditioned_ancestry_without_unrelated_blobs(self):
        from race_ai import keirin_nationwide_cipher_history as archive
        from tests.test_keirin_official_run_history import git

        api = self.api()
        with tempfile.TemporaryDirectory() as folder, patch.dict('os.environ', {
                'GITHUB_RUN_ID': '123456', 'GITHUB_SHA': 'a'*40}):
            root = Path(folder)
            original, payload, base, adjusted, packets, capture = self.comparison_fixture(root)
            day, race = original['day_jst'], original['race_id']
            origin, writer = root/'archive.git', root/'writer'
            git(root, 'init', '--bare', '-b', archive.BRANCH, str(origin))
            git(origin, 'config', 'uploadpack.allowFilter', 'true')
            git(origin, 'config', 'uploadpack.allowReachableSHA1InWant', 'true')
            git(root, 'clone', str(origin), str(writer))
            git(writer, 'config', 'user.name', 'Fixture')
            git(writer, 'config', 'user.email', 'fixture@example.invalid')
            (writer/'unrelated').write_bytes(b'An unrelated archive blob stays on the server')
            git(writer, 'add', '--', 'unrelated')
            git(writer, 'commit', '-qm', 'fixture archive root')
            unrelated = git(writer, 'rev-parse', 'HEAD:unrelated')
            git(writer, 'push', 'origin', 'HEAD:refs/heads/'+archive.BRANCH)

            capture_writer = root/'capture-writer'
            git(root, 'init', '-q', str(capture_writer))
            git(capture_writer, 'remote', 'add', 'origin', origin.as_uri())
            store = api.RecordStore(capture_writer, day, synthetic_local=True,
                                    retry_archive_timeout=True, blobless_fetch=True)
            parent = store.head
            self.assertIn('?' + unrelated, git(capture_writer, 'rev-list', '--objects',
                                              '--missing=print', parent))
            lineage = dict(repo=capture_writer, producer_run_id=payload['producer_run_id'],
                           producer_commit=payload['producer_commit'],
                           cohort_sha256=payload['cohort_sha256'], synthetic_local=True)
            archive.append_once(raw_cipher=base, expected_cipher_sha256=payload['baseline_cipher_sha256'],
                                **lineage)
            form_sha = payload['conditioned_cipher_sha256']
            base_cipher_sha = payload['baseline_cipher_sha256']
            base_prediction_sha = payload['baseline']['prediction_sha256']
            archive.append_conditioned_once(raw_cipher=adjusted, expected_cipher_sha256=form_sha,
                                            expected_baseline_cipher_sha256=base_cipher_sha,
                                            expected_baseline_prediction_sha256=base_prediction_sha, **lineage)
            orig_meta = store.append(kind='original', payload=dict(payload, safe_report=dict(day_jst=day)),
                                     public_pem=self.public,
                                     race_id=race, observed_at=payload['baseline_sealed_at'])
            scored = api.compare_result(original=original, payload=payload, raw_baseline=base,
                                        raw_conditioned=adjusted, packets=packets, final_capture=capture)
            saved = dict(schema=api.RESULT_SCHEMA, day_jst=day, race_id=race,
                         producer_run_id=payload['producer_run_id'], producer_commit=payload['producer_commit'],
                         original_evidence_sha256=orig_meta['evidence_sha256'], origin_packets=packets,
                         final_capture=capture, scored=scored, safe_report=dict(day_jst=day))
            revision = store.append(kind='result', payload=saved, public_pem=self.public, race_id=race,
                                    observed_at='2030-01-15T04:10:00Z', monetary_complete=True)
            self.assertEqual(git(capture_writer, 'merge-base', parent, store.head), parent)
            self.assertIn('?' + unrelated, git(capture_writer, 'rev-list', '--objects',
                                              '--missing=print', store.head))

            def reader(name):
                path = root/name
                path.mkdir()
                git(path, 'init', '-q')
                git(path, 'remote', 'add', 'origin', origin.as_uri())
                git(path, 'config', 'remote.origin.promisor', 'true')
                git(path, 'config', 'remote.origin.partialclonefilter', 'blob:none')
                return path

            shallow = reader('shallow')
            head = api.fetch_partial_head(shallow, synthetic_local=True)
            self.assertEqual(git(shallow, 'rev-list', '--count', head), '1')
            with self.assertRaisesRegex(ValueError, 'CONDITIONED_ARCHIVE_PARENT_NOT_ANCESTOR'):
                archive._read_conditioned_at(shallow, head, race, form_sha, base_cipher_sha,
                                             base_prediction_sha, payload['cohort_sha256'])
            shallow_store = api.RecordStore(shallow, day, index_commit=head, synthetic_local=True)
            with self.assertRaisesRegex(ValueError, 'SAVED_RESULT_NOT_REPRODUCIBLE'):
                api.replay_saved_result(shallow_store, orig_meta, revision, self.private)

            for partial in (reader('fresh-full-ancestry'), shallow):
                with self.subTest(reader=partial.name):
                    self.assertEqual(api.fetch_partial_head(partial, synthetic_local=True,
                                                            with_ancestry=True), head)
                    self.assertEqual(git(partial, 'rev-parse', '--is-shallow-repository'), 'false')
                    complete = api.RecordStore(partial, day, index_commit=head, synthetic_local=True)
                    replay = api.replay_saved_result(complete, orig_meta, revision, self.private)
                    self.assertEqual(replay, api.result_updates(original, scored, capture))
                    self.assertIn('?' + unrelated, git(partial, 'rev-list', '--objects', '--missing=print', head))

    def test_real_crypto_dynamic_server_proofs_and_result_bytes_reach_existing_four_arm_scorer(self):
        with tempfile.TemporaryDirectory() as folder:
            original,payload,raw,adjusted,packets,capture=self.comparison_fixture(folder)
            args=dict(original=original,payload=payload,raw_baseline=raw,raw_conditioned=adjusted,
                packets=packets,final_capture=capture)
            scored=self.api().compare_result(**args)
            self.assertEqual(scored['comparison']['paired_comparable_races'],1)
            self.assertEqual(set(scored['arms']),{'A','B','adjusted_A','adjusted_B'})
            doc=self.api().result_updates(original,scored,capture)
            self.assertEqual(doc['races'][0]['payout_status'],'confirmed')
            self.assertEqual(doc['races'][0]['arms']['C']['state'],'pending')
            changed=deepcopy(packets);changed['readback']['job']['completed_at']='2030-01-15T03:46:00Z'
            with self.assertRaises(ValueError):self.api().compare_result(**dict(args,packets=changed))
            baseline_only=dict(original,conditioned=None)
            just_base=self.api().compare_result(**dict(args,original=baseline_only))
            self.assertIsNone(just_base['comparison']);self.assertEqual(set(just_base['arms']),{'A','B'})
            order=dict(capture,unit_evidence=None,unit_verified_at=None,payout_unit_state='UNAVAILABLE')
            just_order=self.api().compare_result(**dict(args,final_capture=order))
            self.assertIsNone(just_order['comparison'])
            self.assertFalse(just_order['monetary_comparison_eligible'])
            order_doc=self.api().result_updates(original,just_order,order)['races'][0]
            self.assertEqual(order_doc['payout_status'],'pending');self.assertEqual(order_doc['payouts_100yen'],{})
            self.assertIsNone(order_doc['arms']['A']['return_yen'])
            saved=dict(schema=self.api().RESULT_SCHEMA,race_id=original['race_id'],
                original_evidence_sha256='d'*64,origin_packets=packets,final_capture=capture,scored=scored)
            class Store:
                def read(self,meta,key):return saved if meta.get('kind')=='result' else payload
            with patch.object(self.api(),'archived_original',return_value=(raw,adjusted)):
                replay=self.api().replay_saved_result(Store(),dict(evidence_sha256='d'*64),
                    dict(kind='result',monetary_complete=True),self.private)
                self.assertEqual(replay,doc)
                saved['scored']['arms']['A']['points']+=1
                with self.assertRaisesRegex(ValueError,'SAVED_RESULT_NOT_REPRODUCIBLE'):
                    self.api().replay_saved_result(Store(),dict(evidence_sha256='d'*64),
                        dict(kind='result',monetary_complete=True),self.private)


if __name__=='__main__': unittest.main()
