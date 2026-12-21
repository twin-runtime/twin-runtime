"""Simulated physical-class RFC-0006 acceptance tests; no hardware."""
import json
import sqlite3
import unittest
from contextlib import closing
from datetime import timedelta

from reference.runtime_core import RuntimeCore
from reference.edge_fence import EdgeFenceState
from test_core_renewal import RenewalAcceptance, BASE, stamp


class TestPhysicalCoreRenewal(RenewalAcceptance, unittest.TestCase):
    physical = True

    def register(self, enabled=True, boot='boot', execution_class='physical'):
        self.core.register_edge('edge', boot, ['conversation', 'gesture'],
                                execution_class=execution_class,
                                acquire_principal_id='device-admin',
                                simulated_physical_renewal=enabled)

    def test_simulator_enrollment_is_explicit_and_boot_local(self):
        for kind in (None, 'unknown', 'digital'):
            self.deny('renewal_mode_unsupported', self.register, execution_class=kind)
        self.deny('renewal_mode_unsupported', self.register, enabled=1)
        first = self.issue(renewable=True)
        self.register(enabled=False)
        self.assertEqual(self.record(first['lease_id'])['status'], 'revoked')
        self.assertFalse(any(m['kind']=='edge.authority_install' for _,m in self.pending()))
        self.core.activate_session('session', 'autonomous')
        self.deny('renewal_mode_unsupported', self.issue, renewable=True)
        self.assertNotIn('renewal_window_ms', self.issue())

    def test_renewal_preserves_held_slot_epoch_and_audit(self):
        before = self.core.device_slot('edge')
        first = self.issue(requested_seconds=1, max_local_ttl_ms=5000, renewable=True)
        self.assertEqual(first['renewal_window_ms'], 1000)
        self.assertEqual(first['device_epoch'], before['device_epoch'])
        self.assertEqual(self.install(self.pending()[0][1]), (True,'accepted'))
        self.clock.tick(.4)
        after = self.renew(first)
        self.assertEqual(self.core.device_slot('edge'), before)
        self.assertEqual(after['device_epoch'], first['device_epoch'])
        self.assertEqual(after['valid_until'], stamp(BASE+timedelta(seconds=1.4)))
        message = self.pending()[-1][1]
        self.assertEqual(message['device_epoch'], first['device_epoch'])
        self.assertEqual(self.install(message), (True,'accepted'))
        self.assertEqual(self.edge.device_snapshot(), (first['device_epoch'], 'session'))
        event = [x for x in self.core.events('session') if x['event_type']=='lease.renewed'][0]
        self.assertEqual(event['data'], dict(
            prior_sequence=1, new_sequence=2, prior_valid_until=first['valid_until'],
            valid_until=after['valid_until'], generation=first['generation'],
            renewal_window_ms=1000, max_local_ttl_ms=5000,
            last_authorized_at=after['last_authorized_at'], edge_id='edge',
            edge_boot_id='boot', session_policy_id='policy', session_policy_version='1',
            compliance_policy_id='compliance', compliance_policy_version='1',
            outcome='core_authorized', device_epoch=first['device_epoch']))

    def test_enrollment_does_not_acquire_a_free_device(self):
        self.core.register_edge('free-device','boot',['conversation','gesture'],
                                execution_class='physical',acquire_principal_id='device-admin',
                                simulated_physical_renewal=True)
        self.add_session('free-session',edge='free-device')
        self.deny('device_not_acquired',self.core.issue_lease,'free-session','ai','ai',
                  'conversation','grant',renewable=True)
        self.assertEqual(self.core.device_slot('free-device')['state'],'free')
        self.assertEqual(self.core.pending_edge_updates('free-device'),[])

    def test_clock_fault_quarantines_even_before_renewal_commit(self):
        lease=self.issue(renewable=True)
        calls=0
        def wall():
            nonlocal calls
            calls+=1
            return self.clock.wall() if calls==1 else None
        self.core._clock=wall
        self.deny('clock_untrusted',self.renew,lease)
        self.core._clock=self.clock.wall
        slot=self.core.device_slot('edge')
        self.assertEqual((slot['state'],slot['device_epoch'],slot['session_id']),
                         ('quarantined',1,'session'))
        self.assertEqual(self.record(lease['lease_id'])['status'],'revoked')
        self.assertTrue(all(m['kind']=='edge.authority_revoke' for _,m in self.pending()))

    def test_restart_after_release_retains_pending_episode_then_quarantine(self):
        lease=self.issue(renewable=True)
        self.clock.tick(.2)
        lease=self.renew(lease)
        self.core.provision_device_operation('edge','release','device-admin')
        slot=self.core.release_device('session','device-admin',expected_device_epoch=1)
        self.assertEqual((slot['state'],slot['device_epoch']),('transferring',2))
        self.core.close()
        with RuntimeCore(self.path,trusted_clock=self.clock.wall,
                         trusted_monotonic_clock=self.clock.mono) as restarted:
            slot=restarted.device_slot('edge')
            self.assertEqual((slot['state'],slot['device_epoch'],slot['session_id']),
                             ('quarantined',2,'session'))
            self.assertEqual(self.record(lease['lease_id'])['status'],'revoked')
            self.assertFalse(any(m['kind']=='edge.authority_install' for _,m in restarted.pending_edge_updates('edge')))

    def test_contested_holder_and_corrupt_epoch_deny(self):
        self.add_session('contender')
        self.deny('device_busy',self.core.acquire_device,'contender','device-admin')
        self.deny('device_busy',self.core.issue_lease,'contender','ai','ai','conversation','grant',renewable=True)
        lease = self.issue(renewable=True)
        self.clock.tick(.2)
        for epoch,reason in ((True,'lease_record_invalid'),(1.0,'lease_record_invalid'),
                             (2,'renewal_mode_unsupported')):
            self.mutate(lease['lease_id'], lambda x:x.update(device_epoch=epoch))
            self.deny(reason,self.renew,lease)
        self.mutate(lease['lease_id'],lambda x:x.pop('device_epoch'))
        self.deny('renewal_mode_unsupported',self.renew,lease)
        self.assertEqual(len(self.pending()),1)

    def test_live_modes_still_deny_opt_in_with_simulator_enabled(self):
        self.grant['allowed_presence_modes'] += ['bridge','totalmersion']
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute('UPDATE grants SET record=? WHERE grant_id=?',
                       (json.dumps(self.grant),'grant'))
        self.policy['controller_authorizations'][0]['allowed_presence_modes'] += ['bridge','totalmersion']
        self.policy['human_liveness_timeout_ms']=2000
        self.compliance['allowed_presence_modes'] += ['bridge','totalmersion']
        self.policy['version']=self.compliance['version']='2'
        self.core.set_policies('session',self.policy,self.compliance)
        self.core.activate_session('session','autonomous')
        for mode in ('bridge','totalmersion'):
            self.core.change_mode('session',mode,owner_presence_confirmed=True)
            self.deny('renewal_mode_unsupported',self.issue,renewable=True)
            self.assertNotIn('renewal_window_ms',self.issue())

    def test_independent_devices_and_shared_domains_remain_isolated(self):
        eid=self.add_independent_session('independent')
        other=self.core.issue_lease('independent','ai','ai','conversation','grant',renewable=True)
        a=self.issue(renewable=True)
        self.clock.tick(.4)
        self.renew(a)
        self.assertEqual(self.record(other['lease_id']),other)
        self.assertEqual(len(self.core.pending_edge_updates(eid)),1)
        self.core.revoke_session_control('session')
        renewed=self.renew(other)
        self.assertEqual(renewed['installation_sequence'],2)
        self.assertEqual(self.core.device_slot(eid)['state'],'held')

    def test_generation_reserve_and_startup_saturation(self):
        maximum=2**53-1
        lease=self.issue(renewable=True)
        def set_generation(generation):
            self.mutate(lease['lease_id'],lambda x:x.update(generation=generation))
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute('UPDATE lease_generations SET current_generation=? WHERE session_id=?',
                           (generation,'session'))
        set_generation(maximum-3)
        replacement=self.issue(renewable=True)
        self.assertEqual(replacement['generation'],maximum-1)
        self.core.revoke_session_control('session')
        self.assertEqual(self.pending()[-1][1]['generation'],maximum)
        self.core.activate_session('session','autonomous')
        self.deny('generation_exhausted',self.issue,renewable=True)
        self.assertEqual(self.core.device_slot('edge')['state'],'held')
        # A retained impossible active counter must refuse startup without
        # clearing the physical slot or resetting the counter.
        self.mutate(replacement['lease_id'],lambda x:x.update(status='active',generation=maximum))
        self.core.close()
        self.deny('generation_exhausted',RuntimeCore,self.path,trusted_clock=self.clock.wall,
                  trusted_monotonic_clock=self.clock.mono)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute('SELECT state,device_epoch FROM device_slots WHERE edge_id=?',
                                        ('edge',)).fetchone(),('held',1))

    def test_grant_expiry_at_second_clock_sample_fences_holder(self):
        with closing(sqlite3.connect(self.path)) as db, db:
            changed=dict(self.grant,valid_until=stamp(BASE+timedelta(seconds=.7)))
            db.execute('UPDATE grants SET record=? WHERE grant_id=?',(json.dumps(changed),'grant'))
        lease=self.issue(renewable=True)
        self.clock.tick(.4)
        calls=0
        def mono():
            nonlocal calls
            calls+=1
            if calls==2:
                self.clock.tick(.3)
            return self.clock.mono()
        self.core._monotonic_clock=mono
        self.deny('lease_not_active',self.renew,lease)
        self.core._monotonic_clock=self.clock.mono
        self.assertEqual(self.core.device_slot('edge')['state'],'transferring')
        self.assertEqual(self.record(lease['lease_id'])['status'],'revoked')

    def test_invalidation_before_and_after_renewal(self):
        # Separate devices keep terminal transfer state intact for every case.
        for operation in ('release','admin_revoke','end','grant','policy','mode','control'):
            for renew_first in (False,True):
                with self.subTest(operation=operation,renew_first=renew_first):
                    sid=f'{operation}-{renew_first}'
                    eid='edge-'+sid
                    gid='grant-'+sid
                    self.core.register_edge(eid,'boot',['conversation','gesture'],
                        execution_class='physical',acquire_principal_id='device-admin',
                        simulated_physical_renewal=True)
                    self.add_session(sid,edge=eid,grant=gid,live=(operation=='mode'))
                    self.core.acquire_device(sid,'device-admin')
                    self.core.provision_session_end(sid,'end-admin')
                    for op in ('release','admin_revoke'):
                        self.core.provision_device_operation(eid,op,'device-admin')
                    lease=self.core.issue_lease(sid,'ai','ai','conversation',gid,renewable=True)
                    edge=EdgeFenceState(eid,'boot',supported_control_domains=['conversation','gesture'],
                        execution_class='physical',monotonic_clock=self.clock.mono,trusted_wall_clock=self.clock.wall)
                    initial=self.core.pending_edge_updates(eid)[0][1]
                    self.assertEqual(edge.install_authority(initial),(True,'accepted'))
                    self.clock.tick(.05)
                    if renew_first:
                        lease=self.renew(lease)
                    delayed=self.core.pending_edge_updates(eid)[-1][1]
                    if operation=='release':
                        self.core.release_device(sid,'device-admin',expected_device_epoch=1)
                    elif operation=='admin_revoke':
                        self.core.admin_revoke(eid,'device-admin','test',expected_device_epoch=1)
                    elif operation=='end':
                        self.core.end_session(sid,'end-admin')
                    elif operation=='grant':
                        self.core.revoke_grant(gid)
                    elif operation=='mode':
                        self.core.change_mode(sid,'bridge',owner_presence_confirmed=True)
                    elif operation=='policy':
                        self.core.set_policies(sid,dict(self.policy,policy_id='policy-'+sid,
                            session_id=sid,version='2'),dict(self.compliance,policy_id='compliance-'+sid,session_id=sid))
                    else:
                        self.core.revoke_session_control(sid)
                    self.assertEqual(self.record(lease['lease_id'])['status'],'revoked')
                    self.deny('lease_not_active',self.renew,lease)
                    slot=self.core.device_slot(eid)
                    transfer=operation in ('release','admin_revoke','end','grant')
                    self.assertEqual(slot['state'],'transferring' if transfer else 'held')
                    self.assertEqual(slot['device_epoch'],2 if transfer else 1)
                    messages=[m for _,m in self.core.pending_edge_updates(eid)]
                    self.assertTrue(messages)
                    self.assertTrue(all(m['kind']=='edge.authority_revoke' for m in messages))
                    self.assertEqual(edge.install_authority(messages[0]),(True,'accepted'))
                    self.assertEqual(edge.install_authority(delayed),(False,'stale_generation'))

    def test_restart_revokes_and_quarantines_even_without_enrollment(self):
        lease=self.issue(renewable=True)
        self.clock.tick(.2)
        lease=self.renew(lease)
        before=self.core.device_slot('edge')
        self.core.close()
        with RuntimeCore(self.path,trusted_clock=self.clock.wall,
                         trusted_monotonic_clock=self.clock.mono) as restarted:
            self.assertEqual(self.record(lease['lease_id'])['status'],'revoked')
            slot=restarted.device_slot('edge')
            self.assertEqual(slot['state'],'quarantined')
            self.assertEqual(slot['device_epoch'],before['device_epoch'])
            self.assertEqual(slot['session_id'],'session')
            self.assertTrue(all(m['kind']=='edge.authority_revoke' for _,m in restarted.pending_edge_updates('edge')))
            self.deny('lease_not_active',restarted.renew_lease,lease['lease_id'],'ai',
                      expected_installation_sequence=2)
            self.deny('device_state_unverified',restarted.acquire_device,'session','device-admin')

    def test_reboot_invalidates_and_never_admits_old_boot(self):
        lease=self.issue(renewable=True)
        self.clock.tick(.2)
        lease=self.renew(lease)
        delayed=self.pending()[-1][1]
        self.register(boot='boot-next')
        self.assertEqual(self.core.device_slot('edge')['state'],'quarantined')
        self.assertEqual(self.record(lease['lease_id'])['status'],'revoked')
        self.deny('lease_not_active',self.renew,lease)
        self.deny('edge_boot_epoch_reused',self.register,boot='boot')
        new=EdgeFenceState('edge','boot-next',supported_control_domains=['conversation','gesture'],
                           execution_class='physical',monotonic_clock=self.clock.mono,
                           trusted_wall_clock=self.clock.wall)
        self.assertEqual(new.install_authority(delayed),(False,'wrong_edge_epoch'))

    def test_lost_renewal_cannot_revive_expired_edge_or_release_slot(self):
        lease=self.issue(renewable=True)
        self.assertEqual(self.install(self.pending()[0][1]),(True,'accepted'))
        self.clock.tick(.5)
        renewed=self.renew(lease)
        delayed=self.pending()[-1][1]
        self.clock.tick(1)
        self.assertEqual(self.install(delayed),(False,'expired'))
        self.assertEqual(self.core.device_slot('edge')['state'],'held')
        self.clock.tick(.5)
        self.deny('lease_expired',self.renew,renewed)
        self.assertEqual(self.core.device_slot('edge')['device_epoch'],1)

    def test_hold_timeout_commits_even_on_renewal_denial(self):
        lease=self.issue(renewable=True)
        self.core.revoke_session_control('session')
        self.clock.tick(60)
        self.deny('lease_not_active',self.renew,lease)
        slot=self.core.device_slot('edge')
        self.assertEqual(slot['state'],'transferring')
        self.assertEqual(slot['device_epoch'],2)
        self.clock.tick(30)
        self.core.process_lifecycle_deadlines()
        self.assertEqual(self.core.device_slot('edge')['state'],'quarantined')


if __name__=='__main__':
    unittest.main()
