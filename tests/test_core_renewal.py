"""RFC-0006 reference renewal acceptance tests."""
import json
import sqlite3
import tempfile
import threading
from contextlib import closing
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

from reference.runtime_core import RuntimeCore, CoreDenied
from reference.edge_fence import EdgeFenceState

BASE = datetime(2026, 12, 16, 12, tzinfo=timezone.utc)

def stamp(dt):
    return dt.isoformat().replace('+00:00', 'Z')

class Clock:
    def __init__(self):
        self.wall_now = BASE
        self.mono_now = 20.0
    def wall(self):
        return self.wall_now
    def mono(self):
        return self.mono_now
    def tick(self, seconds):
        self.wall_now += timedelta(seconds=seconds)
        self.mono_now += seconds

class RenewalAcceptance:
    physical = False

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'runtime.sqlite'
        self.clock = Clock()
        self.core = RuntimeCore(self.path, trusted_clock=self.clock.wall,
                                trusted_monotonic_clock=self.clock.mono)
        self.addCleanup(self.core.close)
        execution_class = 'physical' if self.physical else 'digital'
        self.core.register_edge('edge', 'boot', ['conversation','gesture'], execution_class=execution_class,
                                acquire_principal_id='device-admin' if self.physical else None,
                                simulated_physical_renewal=self.physical)
        self.edge = EdgeFenceState('edge', 'boot', supported_control_domains=['conversation','gesture'],
                                   execution_class=execution_class, monotonic_clock=self.clock.mono, trusted_wall_clock=self.clock.wall)
        self.grant = {
            'grant_id': 'grant', 'provider_id': 'provider', 'owner_id': 'owner',
            'authorized_subject': 'twin', 'valid_from': stamp(BASE-timedelta(minutes=1)),
            'valid_until': stamp(BASE+timedelta(minutes=30)), 'allowed_presence_modes': ['autonomous'],
            'allowed_control_domains': ['conversation','gesture'], 'status': 'active', 'restrictions': {},
        }
        self.core.provision_grant(self.grant)
        self.core.create_session('session', 'owner', 'twin', ['grant'], 'edge')
        self.policy = {
            'policy_id': 'policy', 'session_id': 'session', 'version': '1', 'status': 'active',
            'controller_authorizations': [{'controller_id':'ai','allowed_presence_modes':['autonomous'],
                                            'allowed_control_domains':['conversation','gesture']}],
            'fallback_autonomous_allowed': False,
        }
        self.compliance = {
            'policy_id':'compliance', 'session_id':'session', 'version':'1', 'status':'active',
            'allowed_presence_modes':['autonomous'], 'allowed_control_domains':['conversation','gesture'],
        }
        self.core.set_policies('session', self.policy, self.compliance)
        self.core.prepare_session('session')
        self.core.activate_session('session', 'autonomous')
        if self.physical:
            self.core.acquire_device('session', 'device-admin')

    def issue(self, **kw):
        return self.core.issue_lease('session','ai','ai','conversation','grant', **kw)
    def renew(self, lease, seq=None, principal='ai'):
        return self.core.renew_lease(lease['lease_id'], principal,
                                     expected_installation_sequence=seq if seq is not None else lease['installation_sequence'])
    def deny(self, reason, fn, *args, **kw):
        with self.assertRaises(CoreDenied) as cm:
            fn(*args, **kw)
        self.assertEqual(cm.exception.reason, reason)
    def pending(self):
        return self.core.pending_edge_updates('edge')
    def install(self, msg):
        return self.edge.install_authority(msg)
    def record(self, lease_id):
        with closing(sqlite3.connect(self.path)) as db, db:
            return json.loads(db.execute('SELECT record FROM leases WHERE lease_id=?',(lease_id,)).fetchone()[0])
    def mutate(self, lease_id, update):
        with closing(sqlite3.connect(self.path)) as db, db:
            row=db.execute('SELECT record FROM leases WHERE lease_id=?',(lease_id,)).fetchone()
            obj=json.loads(row[0]); update(obj)
            db.execute('UPDATE leases SET record=? WHERE lease_id=?',(json.dumps(obj),lease_id))

    def add_session(self, sid, edge='edge', grant='grant', live=False):
        if grant != 'grant':
            self.core.provision_grant(dict(self.grant, grant_id=grant,
                allowed_presence_modes=['autonomous', 'bridge'] if live else ['autonomous']))
        self.core.create_session(sid, 'owner', 'twin', [grant], edge)
        policy = dict(self.policy, policy_id='policy-'+sid, session_id=sid)
        compliance = dict(self.compliance, policy_id='compliance-'+sid, session_id=sid)
        if live:
            policy['human_liveness_timeout_ms'] = 2000
            policy['controller_authorizations'] = [dict(
                self.policy['controller_authorizations'][0],
                allowed_presence_modes=['autonomous', 'bridge'])]
            compliance['allowed_presence_modes'] = ['autonomous', 'bridge']
        self.core.set_policies(sid, policy, compliance)
        self.core.prepare_session(sid)
        self.core.activate_session(sid, 'autonomous')

    def add_independent_session(self,sid):
        eid = 'edge'
        if self.physical:
            eid = 'edge-'+sid
            self.core.register_edge(eid,'boot',['conversation','gesture'],execution_class='physical',
                                    acquire_principal_id='device-admin',simulated_physical_renewal=True)
        self.add_session(sid,edge=eid)
        if self.physical:
            self.core.acquire_device(sid,'device-admin')
        return eid

    def test_three_renewals_keep_identity_and_dedup(self):
        first=self.issue(requested_seconds=10, max_local_ttl_ms=1500, renewable=True)
        self.assertEqual(first['renewal_window_ms'],1500)
        update_id,msg=self.pending()[0]
        self.assertEqual(self.install(msg),(True,'accepted'))
        self.core.acknowledge_edge_update(update_id,'edge')
        cmd=lambda cid:{'command_id':cid,'session_id':'session','control_domain':'conversation',
                        'lease_id':first['lease_id'],'controller_id':'ai','lease_generation':first['generation'],
                        'issued_at':stamp(self.clock.wall_now),'payload':{'text':'hello'}}
        self.assertEqual(self.edge.check_command(cmd('one'),'ai'),(True,'accepted'))
        lease=first
        for seq in range(2,5):
            self.clock.tick(.5)
            lease=self.renew(lease)
            self.assertEqual((lease['installation_sequence'],lease['issued_at'],lease['generation']),
                             (seq,first['issued_at'],first['generation']))
            update_id,msg=self.pending()[0]
            self.assertEqual(self.install(msg),(True,'accepted'))
            self.core.acknowledge_edge_update(update_id,'edge')
        self.assertEqual(self.edge.check_command(cmd('one'),'ai')[0],False)
        self.assertEqual(self.edge.check_command(cmd('two'),'ai'),(True,'accepted'))
        self.assertEqual(sum(e['event_type']=='lease.renewed' for e in self.core.events('session')),3)
        self.assertFalse(any(e['event_type']=='control.handover' for e in self.core.events('session')))

    def test_opt_in_and_denial_compatibility(self):
        self.deny('invalid_renewable',self.issue,renewable=1)
        self.deny('invalid_renewable',self.issue,renewable='true')
        legacy=self.issue()
        self.assertNotIn('renewal_window_ms',legacy)
        self.deny('lease_not_renewable',self.renew,legacy)
        self.deny('controller_mismatch',self.renew,legacy,principal='intruder')
        self.assertEqual(len([m for _,m in self.pending() if m['kind']=='edge.authority_install']),1)

    def test_cas_and_unauthorized_cannot_reveal_record(self):
        lease=self.issue(renewable=True)
        self.clock.tick(.4)
        errors=[]; successes=[]
        def worker():
            try: successes.append(self.renew(lease))
            except CoreDenied as e: errors.append(e.reason)
        threads=[threading.Thread(target=worker) for _ in range(4)]
        for thread in threads: thread.start()
        for thread in threads: thread.join()
        self.assertEqual(len(successes),1)
        self.assertEqual(errors,['lease_sequence_mismatch']*3)
        self.assertEqual(sum(m['kind']=='edge.authority_install' for _,m in self.pending()),2)
        self.deny('controller_mismatch',self.renew,lease,principal='intruder')

    def test_nonextending_expired_and_lost_response(self):
        lease=self.issue(renewable=True)
        self.deny('lease_not_extendable',self.renew,lease)
        self.assertEqual(self.record(lease['lease_id'])['installation_sequence'],1)
        self.clock.tick(.5)
        updated=self.renew(lease)
        self.deny('lease_sequence_mismatch',self.renew,lease)
        self.assertEqual(self.record(lease['lease_id']),updated)
        self.clock.tick(1.6)
        self.deny('lease_expired',self.renew,updated)

    def test_corrupt_opt_in_record_and_partial_marker_fail_closed(self):
        lease=self.issue(renewable=True)
        self.mutate(lease['lease_id'],lambda x: x.pop('last_authorized_at'))
        self.deny('controller_mismatch',self.renew,lease,principal='intruder')
        self.deny('lease_record_invalid',self.renew,lease)
        self.core.close()
        self.deny('lease_record_invalid', RuntimeCore,self.path,
                  trusted_clock=self.clock.wall,trusted_monotonic_clock=self.clock.mono)


    def test_startup_rejects_malformed_legacy_generation_and_counter(self):
        lease = self.issue()
        self.core.close()
        original = self.record(lease['lease_id'])
        def reopen():
            return RuntimeCore(self.path, trusted_clock=self.clock.wall,
                               trusted_monotonic_clock=self.clock.mono)
        for value in (True, None, '1'):
            with self.subTest(generation=value):
                self.mutate(lease['lease_id'], lambda x: x.update(generation=value))
                self.deny('lease_record_invalid', reopen)
        self.mutate(lease['lease_id'], lambda x: x.pop('generation'))
        self.deny('lease_record_invalid', reopen)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('UPDATE leases SET record=? WHERE lease_id=?',
                       (json.dumps(original), lease['lease_id']))
            db.execute('UPDATE lease_generations SET current_generation=? '
                       'WHERE session_id=? AND control_domain=?', ('corrupt', 'session', 'conversation'))
        self.deny('lease_record_invalid', reopen)

    def test_edge_sequence_delivery_gap_and_replay(self):
        first = self.issue(renewable=True)
        first_id, first_msg = self.pending()[0]
        self.clock.tick(.3)
        self.renew(first)
        second_id, second_msg = self.pending()[1]
        self.assertEqual(self.install(second_msg), (False, 'stale_installation'))
        self.assertEqual(self.install(first_msg), (True, 'accepted'))
        self.core.acknowledge_edge_update(first_id, 'edge')
        self.clock.tick(.3)
        self.renew(dict(first, installation_sequence=2))
        third_id, third_msg = self.pending()[-1]
        self.assertEqual(self.install(third_msg), (True, 'accepted'))
        self.assertEqual(self.install(second_msg), (False, 'stale_installation'))
        self.assertEqual(self.install(third_msg), (False, 'stale_installation'))
        self.assertEqual(self.edge._marks[('session', 'conversation')].installation_sequence, 3)
        self.assertNotEqual(second_id, third_id)

    def test_expired_delivery_and_sequence_exhaustion(self):
        lease = self.issue(renewable=True)
        _, install = self.pending()[0]
        self.clock.tick(1.5)
        self.assertEqual(self.install(install), (False, 'expired'))
        # A fresh lease with a valid window can still reach the sequence cap.
        newer = self.issue(renewable=True)
        self.mutate(newer['lease_id'],
                    lambda x: x.update(installation_sequence=2**53-1))
        self.clock.tick(.2)
        self.deny('installation_sequence_exhausted', self.core.renew_lease,
                  newer['lease_id'], 'ai', expected_installation_sequence=2**53-1)
        self.assertEqual(self.record(newer['lease_id'])['installation_sequence'], 2**53-1)

    def test_second_clock_maintenance_persists_on_cas_denial(self):
        lease = self.issue(renewable=True)
        self.core.register_edge('physical', 'boot-p', ['conversation'],
                                execution_class='physical', acquire_principal_id='device-admin')
        self.add_session('physical-session', edge='physical')
        self.core.acquire_device('physical-session', 'device-admin')
        self.core.revoke_session_control('physical-session')
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('UPDATE device_hold_deadlines SET deadline=? WHERE edge_id=?',
                       (stamp(BASE+timedelta(milliseconds=200)), 'physical'))
        calls = 0
        def mono():
            nonlocal calls
            calls += 1
            if calls == 2:
                self.clock.tick(.3)
            return self.clock.mono()
        self.core._monotonic_clock = mono
        self.deny('lease_sequence_mismatch', self.core.renew_lease,
                  lease['lease_id'], 'ai', expected_installation_sequence=2)
        with closing(sqlite3.connect(self.path)) as db:
            state = db.execute('SELECT state FROM device_slots WHERE edge_id=?',
                               ('physical',)).fetchone()[0]
        self.assertEqual(state, 'transferring')
        self.assertEqual(self.record(lease['lease_id'])['installation_sequence'], 1)

    def test_partial_revoked_marker_and_inconsistent_timestamps_on_restart(self):
        lease = self.issue(renewable=True)
        original = self.record(lease['lease_id'])
        self.core.close()
        for update in (
            lambda x: x.update(last_authorized_at=stamp(BASE+timedelta(milliseconds=1))),
            lambda x: x.update(valid_until=stamp(BASE+timedelta(seconds=30))),
            lambda x: x.update(status='revoked', last_authorized_at=None),
            lambda x: x.update(status='revoked', renewal_window_ms=True),
        ):
            with self.subTest(update=update):
                with closing(sqlite3.connect(self.path)) as db, db:
                    obj = dict(original)
                    update(obj)
                    db.execute('UPDATE leases SET record=? WHERE lease_id=?',
                               (json.dumps(obj), lease['lease_id']))
                self.deny('lease_record_invalid', RuntimeCore, self.path,
                          trusted_clock=self.clock.wall, trusted_monotonic_clock=self.clock.mono)

    def test_generation_reserve_does_not_revoke_live_lease_on_failed_issue(self):
        lease=self.issue()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('UPDATE lease_generations SET current_generation=? WHERE session_id=? AND control_domain=?',
                       (2**53-3,'session','conversation'))
            obj=self.record(lease['lease_id']); obj['generation']=2**53-3
            db.execute('UPDATE leases SET record=? WHERE lease_id=?',(json.dumps(obj),lease['lease_id']))
        self.deny('generation_exhausted', self.issue)
        self.assertEqual(self.record(lease['lease_id'])['status'],'active')
        self.assertFalse(any(m['kind']=='edge.authority_revoke' for _,m in self.pending()))

    def test_expiry_cap_and_nonextension_keep_original_state(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            grant = json.loads(db.execute('SELECT record FROM grants WHERE grant_id=?',('grant',)).fetchone()[0])
            grant['valid_until'] = stamp(BASE+timedelta(seconds=2))
            db.execute('UPDATE grants SET record=? WHERE grant_id=?',(json.dumps(grant),'grant'))
        lease=self.issue(renewable=True)
        self.assertEqual(lease['valid_until'],stamp(BASE+timedelta(seconds=1.5)))
        self.clock.tick(.8)
        updated=self.renew(lease)
        self.assertEqual(updated['valid_until'],stamp(BASE+timedelta(seconds=2)))
        self.clock.tick(.1)
        count=len(self.pending())
        self.deny('lease_not_extendable',self.renew,updated)
        self.assertEqual(self.record(lease['lease_id']),updated)
        self.assertEqual(len(self.pending()),count)

    def test_policy_change_revokes_and_retires_queued_install(self):
        lease=self.issue(renewable=True)
        new_policy=dict(self.policy,version='2')
        self.core.set_policies('session',new_policy,self.compliance)
        self.assertEqual(self.record(lease['lease_id'])['status'],'revoked')
        self.assertEqual([msg['kind'] for _,msg in self.pending()],['edge.authority_revoke'])
        self.deny('lease_not_active',self.renew,lease)


    def test_atomic_rollback_on_event_failure(self):
        lease=self.issue(renewable=True)
        self.clock.tick(.4)
        before=self.record(lease['lease_id'])
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TRIGGER reject_renewal_event BEFORE INSERT ON events '
                       "WHEN json_extract(NEW.record,'$.event_type')='lease.renewed' "
                       "BEGIN SELECT RAISE(ABORT,'forced failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.renew(lease)
        self.assertEqual(before,self.record(lease['lease_id']))
        self.assertEqual([m['installation_sequence'] for _,m in self.pending()
                          if m['kind']=='edge.authority_install'],[1])

    def test_schema_requires_both_markers_and_runtime_rejects_integral_float(self):
        from jsonschema import Draft202012Validator
        schema=json.loads((Path(__file__).parents[1]/'spec/v0.1/control-lease.schema.json').read_text())
        lease=self.issue(renewable=True)
        invalid=dict(lease); invalid.pop('last_authorized_at')
        self.assertFalse(Draft202012Validator(schema).is_valid(invalid))
        invalid=dict(lease); invalid.pop('renewal_window_ms')
        self.assertFalse(Draft202012Validator(schema).is_valid(invalid))
        for field in ('generation', 'installation_sequence', 'renewal_window_ms', 'max_local_ttl_ms'):
            invalid=dict(lease); invalid[field]=True
            # JSON Schema treats bool separately from integer; runtime must
            # also reject corrupted records regardless of validator behavior.
            self.assertFalse(Draft202012Validator(schema).is_valid(invalid))
        self.mutate(lease['lease_id'],lambda record:record.update(renewal_window_ms=1500.0))
        self.deny('lease_record_invalid',self.renew,lease)

    def test_delivery_outbox_failure_rolls_back_after_clock_watermark(self):
        lease = self.issue(renewable=True)
        self.clock.tick(.2)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TRIGGER reject_renewal_outbox BEFORE INSERT ON edge_outbox '
                       "WHEN json_extract(NEW.payload,'$.installation_sequence')=2 "
                       "BEGIN SELECT RAISE(ABORT,'forced failure'); END")
        before = self.record(lease['lease_id'])
        with self.assertRaises(sqlite3.IntegrityError):
            self.renew(lease)
        self.assertEqual(self.record(lease['lease_id']), before)
        with closing(sqlite3.connect(self.path)) as db:
            watermark = db.execute('SELECT last_seen FROM runtime_clock WHERE singleton=1').fetchone()[0]
        self.assertEqual(watermark, stamp(self.clock.wall_now))
        self.assertEqual([msg['installation_sequence'] for _,msg in self.pending()
                          if msg['kind']=='edge.authority_install'], [1])

    def test_renewal_rechecks_scope_boot_grant_and_edge_class(self):
        lease = self.issue(renewable=True)
        original = self.record(lease['lease_id'])
        for field, value, reason in (
            ('control_domain', 'gesture', 'lease_record_invalid'),
            ('generation', 5, 'lease_record_invalid'),
            ('edge_boot_id', 'wrong-boot', 'renewal_mode_unsupported'),
        ):
            with self.subTest(field=field):
                self.mutate(lease['lease_id'], lambda x: x.update({field:value}))
                self.clock.tick(.01)
                self.deny(reason, self.renew, lease)
                with closing(sqlite3.connect(self.path)) as db, db:
                    db.execute('UPDATE leases SET record=? WHERE lease_id=?',
                               (json.dumps(original), lease['lease_id']))
        with closing(sqlite3.connect(self.path)) as db, db:
            changed = dict(self.grant, restrictions={'unknown_scope': True})
            db.execute('UPDATE grants SET record=? WHERE grant_id=?',
                       (json.dumps(changed), 'grant'))
        if self.physical:
            # Loss of the last supporting Grant fences the physical holder
            # during maintenance before renewal authorization.
            self.deny('lease_not_active', self.renew, lease)
            self.assertEqual(self.record(lease['lease_id'])['status'], 'revoked')
            self.assertEqual(self.core.device_slot('edge')['state'], 'transferring')
        else:
            self.deny('unknown_grant_restrictions', self.renew, lease)
            self.assertEqual(self.record(lease['lease_id']), original)

    def test_second_clock_observation_cannot_renew_expired_authority(self):
        lease=self.issue(renewable=True)
        calls=0
        def mono():
            nonlocal calls
            calls+=1
            if calls==2:
                self.clock.tick(1.6)
            return self.clock.mono()
        self.core._monotonic_clock=mono
        self.deny('lease_expired',self.renew,lease)
        with closing(sqlite3.connect(self.path)) as db, db:
            watermark=db.execute('SELECT last_seen FROM runtime_clock WHERE singleton=1').fetchone()[0]
        self.assertEqual(watermark,stamp(self.clock.wall_now))
        self.assertEqual(self.record(lease['lease_id'])['installation_sequence'],1)

    def test_fresh_clock_fault_commits_revocation_before_denial(self):
        lease=self.issue(renewable=True)
        calls=0
        def wall():
            nonlocal calls
            calls+=1
            return self.clock.wall() if calls==1 else None
        self.core._clock=wall
        self.deny('clock_untrusted',self.renew,lease)
        self.core._clock=self.clock.wall
        self.assertEqual(self.record(lease['lease_id'])['status'],'revoked')
        self.assertEqual(self.core.session_snapshot('session')['session_status'],'suspended')
        self.assertFalse(any(m['kind']=='edge.authority_install' for _,m in self.pending()))


    def test_domain_renewal_leaves_other_scope_and_generation_alone(self):
        first=self.issue(renewable=True)
        second=self.core.issue_lease('session','ai','ai','gesture','grant',renewable=True)
        self.clock.tick(.5)
        changed=self.renew(first)
        self.assertEqual(self.record(second['lease_id']),second)
        self.assertEqual(changed['generation'],first['generation'])
        self.assertEqual(sum(m['control_domain']=='gesture' for _,m in self.pending()),1)

    def test_generation_max_inactive_scope_cannot_reissue(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('INSERT INTO lease_generations VALUES(?,?,?)',('session','conversation',2**53-1))
        self.deny('generation_exhausted',self.issue)
        self.assertEqual(self.core.active_leases('session'),[])

    def test_corrupt_inactive_counter_denied_consistently(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('INSERT INTO lease_generations VALUES(?,?,?)',
                       ('session', 'conversation', 'corrupt'))
        self.deny('lease_record_invalid', self.issue)
        self.assertEqual(self.core.active_leases('session'), [])

    def test_startup_rejects_mismatched_active_scope_counter(self):
        self.issue(renewable=True)
        self.core.close()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('UPDATE lease_generations SET current_generation=10 WHERE session_id=?',('session',))
        self.deny('lease_record_invalid',RuntimeCore,self.path,
                  trusted_clock=self.clock.wall,trusted_monotonic_clock=self.clock.mono)

    def test_malformed_sequence_and_id_are_denied(self):
        lease=self.issue(renewable=True)
        for value in (True, 1.0, 0, 2**53):
            self.deny('lease_sequence_mismatch',self.renew,lease,seq=value)
        self.deny('unknown_lease',self.core.renew_lease,[], 'ai',expected_installation_sequence=1)

    def test_issue_renew_race_both_orders_and_failed_replacement_rollback(self):
        for first_operation in ('issue', 'renew'):
            sid = 'race-'+first_operation
            eid = self.add_independent_session(sid)
            lease = self.core.issue_lease(sid, 'ai', 'ai', 'conversation', 'grant', renewable=True)
            self.clock.tick(.1)
            entered, release, contender = threading.Event(), threading.Event(), threading.Event()
            results = {}
            original_context = self.core._context
            def paused_context(db, session, mode):
                if threading.current_thread().name == first_operation+'-first' and session['session_id']==sid:
                    entered.set()
                    if not release.wait(3):
                        raise AssertionError('first worker was never released')
                return original_context(db, session, mode)
            def run(operation, first=False):
                if not first:
                    contender.set()
                try:
                    if operation=='issue':
                        results[operation] = self.core.issue_lease(
                            sid, 'ai', 'ai', 'conversation', 'grant')
                    else:
                        results[operation] = self.core.renew_lease(
                            lease['lease_id'], 'ai', expected_installation_sequence=1)
                except CoreDenied as error:
                    results[operation] = error.reason
            self.core._context = paused_context
            second_operation = 'renew' if first_operation=='issue' else 'issue'
            first = threading.Thread(target=run, name=first_operation+'-first',
                                     args=(first_operation, True))
            second = threading.Thread(target=run, name=second_operation+'-second',
                                      args=(second_operation,))
            try:
                first.start()
                self.assertTrue(entered.wait(3))
                second.start()
                self.assertTrue(contender.wait(3))
            finally:
                release.set()
                first.join(3)
                if second.ident is not None:
                    second.join(3)
                self.core._context = original_context
            self.assertFalse(first.is_alive() or second.is_alive())
            self.assertIsInstance(results['issue'], dict)
            if first_operation=='issue':
                self.assertEqual(results['renew'], 'lease_not_active')
            else:
                self.assertEqual(results['renew']['installation_sequence'], 2)
            self.assertEqual(self.record(lease['lease_id'])['status'], 'revoked')
            self.assertEqual([msg['kind'] for _,msg in self.core.pending_edge_updates(eid) if msg['session_id']==sid],
                             ['edge.authority_revoke', 'edge.authority_install'])

        sid = 'failed-replacement'
        eid = self.add_independent_session(sid)
        live = self.core.issue_lease(sid, 'ai', 'ai', 'conversation', 'grant', renewable=True)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('CREATE TRIGGER reject_replacement BEFORE INSERT ON events '
                       "WHEN json_extract(NEW.record,'$.event_type')='lease.issued' "
                       f"AND json_extract(NEW.record,'$.session_id')='{sid}' "
                       "BEGIN SELECT RAISE(ABORT,'forced failure'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            self.core.issue_lease(sid, 'ai', 'ai', 'conversation', 'grant')
        self.assertEqual(self.record(live['lease_id'])['status'], 'active')
        self.assertEqual([msg['installation_sequence'] for _,msg in self.core.pending_edge_updates(eid)
                          if msg['session_id']==sid and msg['kind']=='edge.authority_install'], [1])
        self.clock.tick(.2)
        self.assertEqual(self.core.renew_lease(live['lease_id'], 'ai',
                         expected_installation_sequence=1)['installation_sequence'], 2)

class TestCoreRenewal(RenewalAcceptance, unittest.TestCase):
    def test_replacement_discards_opt_in_pending_updates(self):
        self.add_session('unrelated')
        unrelated = self.core.issue_lease('unrelated', 'ai', 'ai', 'conversation',
                                           'grant', renewable=True)
        lease=self.issue(renewable=True)
        self.clock.tick(.5)
        self.renew(lease)
        newer=self.issue()
        self.assertGreater(newer['generation'],lease['generation'])
        pending=[msg for _,msg in self.pending() if msg['session_id']=='session']
        self.assertEqual([x['kind'] for x in pending],['edge.authority_revoke','edge.authority_install'])
        self.assertEqual([msg['installation_sequence'] for _,msg in self.pending()
                          if msg['session_id']=='unrelated'], [1])
        self.assertEqual(self.record(unrelated['lease_id'])['status'], 'active')
        self.deny('lease_not_active',self.renew,dict(lease,installation_sequence=2))


    def test_restart_retires_only_opt_in_digital(self):
        lease=self.issue(renewable=True)
        self.core.close()
        with RuntimeCore(self.path,trusted_clock=self.clock.wall,
                         trusted_monotonic_clock=self.clock.mono) as restarted:
            self.assertEqual(restarted.active_leases('session'),[])
            self.assertEqual(self.record(lease['lease_id'])['status'],'revoked')
            self.assertEqual([m['kind'] for _,m in restarted.pending_edge_updates('edge')],
                             ['edge.authority_revoke'])


    def test_digital_only_and_bridge_denied(self):
        # Permit live modes in the surrounding policies so the renewal gate
        # itself, rather than policy validation, makes the decision.
        self.grant['allowed_presence_modes'] += ['bridge', 'totalmersion']
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('UPDATE grants SET record=? WHERE grant_id=?',
                       (json.dumps(self.grant), 'grant'))
        self.policy['controller_authorizations'][0]['allowed_presence_modes'] += ['bridge', 'totalmersion']
        self.policy['human_liveness_timeout_ms'] = 2000
        self.compliance['allowed_presence_modes'] += ['bridge', 'totalmersion']
        self.policy['version'] = '2'
        self.compliance['version'] = '2'
        self.core.set_policies('session', self.policy, self.compliance)
        self.core.activate_session('session', 'autonomous')
        for mode in ('bridge', 'totalmersion'):
            with self.subTest(mode=mode):
                self.core.change_mode('session', mode, owner_presence_confirmed=True)
                self.deny('renewal_mode_unsupported', self.issue, renewable=True)
        self.core.change_mode('session', 'autonomous')
        self.core.register_edge('edge','boot',['conversation','gesture'],execution_class='physical',acquire_principal_id='device-admin')
        self.core.activate_session('session','autonomous')
        self.core.acquire_device('session','device-admin')
        self.deny('renewal_mode_unsupported',self.issue,renewable=True)


    def test_active_max_startup_and_replacement_reserve(self):
        lease = self.issue()
        self.core.close()
        with closing(sqlite3.connect(self.path)) as db, db:
            obj = self.record(lease['lease_id'])
            obj['generation'] = 2**53-1
            db.execute('UPDATE leases SET record=? WHERE lease_id=?',
                       (json.dumps(obj), lease['lease_id']))
            db.execute('UPDATE lease_generations SET current_generation=? '
                       'WHERE session_id=? AND control_domain=?', (2**53-1, 'session', 'conversation'))
        self.deny('generation_exhausted', RuntimeCore, self.path,
                  trusted_clock=self.clock.wall, trusted_monotonic_clock=self.clock.mono)
        with closing(sqlite3.connect(self.path)) as db, db:
            obj['generation'] = (2**53-1)-3
            db.execute('UPDATE leases SET record=? WHERE lease_id=?',
                       (json.dumps(obj), lease['lease_id']))
            db.execute('UPDATE lease_generations SET current_generation=? '
                       'WHERE session_id=? AND control_domain=?', ((2**53-1)-3, 'session', 'conversation'))
        self.core = RuntimeCore(self.path, trusted_clock=self.clock.wall,
                                trusted_monotonic_clock=self.clock.mono)
        self.addCleanup(self.core.close)
        replacement = self.issue()
        self.assertEqual(replacement['generation'], (2**53-1)-1)
        self.core.revoke_session_control('session')
        with closing(sqlite3.connect(self.path)) as db:
            generation = db.execute('SELECT current_generation FROM lease_generations '
                                    'WHERE session_id=? AND control_domain=?',
                                    ('session', 'conversation')).fetchone()[0]
        self.assertEqual(generation, 2**53-1)


    def test_two_digital_sessions_have_independent_renewal_and_outbox(self):
        self.add_session('other')
        first = self.issue(renewable=True)
        other = self.core.issue_lease('other', 'ai', 'ai', 'conversation', 'grant', renewable=True)
        self.clock.tick(.4)
        self.renew(first)
        self.assertEqual(self.record(other['lease_id']), other)
        self.assertEqual([msg['installation_sequence'] for _, msg in self.pending()
                          if msg['session_id']=='other'], [1])
        self.core.revoke_session_control('session')
        self.assertEqual(self.record(other['lease_id'])['status'], 'active')
        self.assertEqual(self.core.renew_lease(other['lease_id'], 'ai',
                         expected_installation_sequence=1)['installation_sequence'], 2)


    def test_invalidation_before_and_after_renewal(self):
        operations = ('grant', 'mode', 'end', 'control')
        for operation in operations:
            for order in ('before', 'after'):
                sid = f'{operation}-{order}'
                gid = f'grant-{sid}'
                self.add_session(sid, grant=gid, live=(operation=='mode'))
                self.core.provision_session_end(sid, 'session-admin')
                lease = self.core.issue_lease(sid, 'ai', 'ai', 'conversation', gid,
                                              renewable=True)
                self.clock.tick(.01)
                if order=='after':
                    lease = self.core.renew_lease(lease['lease_id'], 'ai',
                             expected_installation_sequence=1)
                if operation=='grant':
                    self.core.revoke_grant(gid)
                elif operation=='mode':
                    self.core.change_mode(sid, 'bridge', owner_presence_confirmed=True)
                elif operation=='end':
                    self.core.end_session(sid, 'session-admin')
                else:
                    self.core.revoke_session_control(sid)
                self.assertEqual(self.record(lease['lease_id'])['status'], 'revoked')
                self.assertFalse(any(msg['kind']=='edge.authority_install'
                                     for _,msg in self.pending() if msg['session_id']==sid))
                self.deny('lease_not_active', self.core.renew_lease,
                          lease['lease_id'], 'ai',
                          expected_installation_sequence=lease['installation_sequence'])


    def test_edge_reboot_and_late_install_fail_closed(self):
        lease=self.issue(renewable=True)
        update_id,msg=self.pending()[0]
        self.assertEqual(self.install(msg),(True,'accepted'))
        self.core.acknowledge_edge_update(update_id,'edge')
        self.clock.tick(1.51)
        self.assertFalse(self.edge.check_command({
            'command_id':'old','session_id':'session','control_domain':'conversation',
            'lease_id':lease['lease_id'],'controller_id':'ai','lease_generation':lease['generation'],
            'issued_at':stamp(self.clock.wall_now),'payload':{'text':'hello'}},'ai')[0])
        self.core.register_edge('edge','boot-next',['conversation','gesture'],execution_class='digital')
        self.assertEqual(self.record(lease['lease_id'])['status'],'revoked')
        self.assertEqual([m['kind'] for _,m in self.pending()],['edge.authority_revoke'])


    def test_reused_boot_and_lost_response_reconciliation(self):
        lease = self.issue(renewable=True)
        self.clock.tick(.2)
        updated = self.renew(lease)
        self.deny('lease_sequence_mismatch', self.renew, lease)
        self.assertEqual(self.record(lease['lease_id']), updated)
        self.core.register_edge('edge', 'boot-next', ['conversation','gesture'],
                                execution_class='digital')
        self.assertEqual(self.record(lease['lease_id'])['status'], 'revoked')
        self.deny('edge_boot_epoch_reused', self.core.register_edge,
                  'edge', 'boot', ['conversation','gesture'], execution_class='digital')
        self.deny('lease_not_active', self.renew, updated)


    def test_restart_mixed_digital_and_physical_authority(self):
        opt_in = self.issue(renewable=True)
        self.add_session('legacy')
        legacy = self.core.issue_lease('legacy', 'ai', 'ai', 'conversation', 'grant')
        self.core.register_edge('physical', 'boot-p', ['conversation'],
                                execution_class='physical', acquire_principal_id='device-admin')
        self.add_session('physical-session', edge='physical')
        self.core.acquire_device('physical-session', 'device-admin')
        self.core.close()
        with RuntimeCore(self.path, trusted_clock=self.clock.wall,
                         trusted_monotonic_clock=self.clock.mono) as restarted:
            self.assertEqual(self.record(opt_in['lease_id'])['status'], 'revoked')
            self.assertEqual(self.record(legacy['lease_id'])['status'], 'active')
            with closing(sqlite3.connect(self.path)) as db:
                state = db.execute('SELECT state FROM device_slots WHERE edge_id=?',
                                   ('physical',)).fetchone()[0]
            self.assertEqual(state, 'quarantined')
            self.assertEqual(restarted.active_leases('legacy')[0]['lease_id'],
                             legacy['lease_id'])


    def test_restart_retains_legacy_digital_path(self):
        lease=self.issue()
        self.core.close()
        with RuntimeCore(self.path,trusted_clock=self.clock.wall,
                         trusted_monotonic_clock=self.clock.mono) as restarted:
            self.assertEqual(restarted.active_leases('session')[0]['lease_id'],lease['lease_id'])


if __name__=='__main__': unittest.main()
