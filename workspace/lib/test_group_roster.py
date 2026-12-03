"""Authoritative local presence, durable intent, transaction and send safety."""
import copy
import json
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import patch

import group_roster
import operator_config
import operator_writer
import promo_config
import promo_membership
from roster_test_support import inventory
from test_console_campaigns import MemoryStore, ENV, payload
from test_operator_config import JID_A, JID_B


class RosterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.env = {'OPENCLAW_STATE_DIR': self.temp.name}
        self.now = time.time()
        self.membership = {'defaults': {'activity': 'quiet', 'accounts': {'ads': {'number': '+123'}, 'default': {'number': '+456'}}},
                           'groups': {JID_A: {'promos': ['demo'], 'daily_cap': 2, 'account': 'ads', 'note': 'keep'}}, 'promos': {}}

    def read(self):
        return group_roster.resolve(self.membership, self.env, self.now)

    def save(self, doc):
        (Path(self.temp.name) / 'runtime/whatsapp-groups' / (doc['accountId'] + '.json')).write_text(json.dumps(doc))

    def test_saved_records_never_supply_presence_and_new_groups_need_no_settings(self):
        self.assertEqual(self.read()[0]['groups'], {})
        inventory(self.temp.name, [JID_B], 'ads', self.now)
        result, status = self.read()
        self.assertEqual(set(result['groups']), {JID_B})
        self.assertEqual(result['groups'][JID_B]['promos'], [])
        self.assertEqual(result['groups'][JID_B]['activity'], 'quiet')
        self.assertEqual(result['groups'][JID_B]['account'], 'ads')
        self.assertEqual(status['version'], 1)
        self.assertFalse(JID_B in self.membership['groups'])

    def test_shared_group_fails_over_once_without_losing_intent_or_touching_firestore(self):
        ads = inventory(self.temp.name, [JID_A], 'ads', self.now)
        inventory(self.temp.name, [JID_A], 'default', self.now)
        before = copy.deepcopy(self.membership)
        with patch.object(operator_config, 'fetch', side_effect=AssertionError('Firestore read')), \
             patch.object(operator_writer, 'commit', side_effect=AssertionError('Firestore write')):
            group = self.read()[0]['groups'][JID_A]
            self.assertEqual(group['account'], 'ads')
            ads['connection']['connected'] = False
            self.save(ads)
            result, _ = self.read()
            self.assertEqual(list(result['groups']), [JID_A])
            self.assertEqual(result['groups'][JID_A]['account'], 'default')
            self.assertEqual(result['groups'][JID_A]['daily_cap'], 2)
            self.assertEqual(self.membership, before)

    def test_expiry_reconnect_identity_and_current_generation(self):
        doc = inventory(self.temp.name, [JID_A], 'ads', self.now)
        revision = self.read()[1]['revision']
        self.now += 91
        self.assertEqual(self.read()[0]['groups'], {})
        self.assertNotEqual(self.read()[1]['revision'], revision)
        doc = inventory(self.temp.name, [JID_A], 'ads', self.now, generation='new')
        doc['scanGeneration'] = 'old'
        self.save(doc)
        self.assertEqual(self.read()[0]['groups'], {})
        doc['scanGeneration'] = 'new'
        self.save(doc)
        self.assertEqual(self.read()[0]['groups'][JID_A]['promos'], ['demo'])
        doc['lastSuccessAt'] = group_roster.stamp(self.now - 7201)
        self.save(doc)
        self.assertEqual(self.read()[0]['groups'], {})

    def test_paused_inventory_is_configuration_only_and_unlink_invalidates_it(self):
        inventory(self.temp.name, [JID_A], 'ads', self.now, connected=False)
        controls = Path(self.temp.name) / 'runtime/whatsapp-roster-control'
        controls.mkdir()
        filename = controls / 'ads.json'
        control = {'state': 'paused', 'identity': 'test-number', 'at': group_roster.stamp(self.now + 1)}
        filename.write_text(json.dumps(control))
        self.now += 10000
        result, _ = self.read()
        self.assertFalse(result['groups'][JID_A]['canPost'])
        self.assertEqual(promo_membership.groups_for_promo(result, 'demo'), ([], {}))
        self.assertEqual(promo_membership.groups_for_promo(result, 'demo', include_paused=True)[0], [JID_A])
        control['identity'] = 'other-number'
        filename.write_text(json.dumps(control))
        self.assertEqual(self.read()[0]['groups'], {})
        control.update(identity='test-number', state='unlinked')
        filename.write_text(json.dumps(control))
        self.assertEqual(self.read()[0]['groups'], {})

    def test_legacy_corrupt_and_disabled_discovery_fail_closed(self):
        doc = inventory(self.temp.name, [JID_A], 'ads', self.now)
        doc.pop('connection')
        self.save(doc)
        self.assertEqual(self.read()[0]['groups'], {})
        inventory(self.temp.name, [JID_A], 'ads', self.now)
        self.env['GENAIE_GROUP_DISCOVERY'] = '0'
        self.assertEqual(self.read()[0]['groups'], {})

    def test_first_assignment_is_atomic_sparse_and_conflicts_roll_back(self):
        store = MemoryStore()
        del store.docs['groups'][JID_A]
        inventory(self.temp.name, [JID_A, JID_B], now=self.now)
        change = {'id': JID_A, 'fields': {'promos': ['cv']}, 'expected': {'promos': []}}
        operator_writer.write_group_batch([change], 'Operator', self.env, store=store)
        self.assertEqual(store.get('groups', JID_A)['promos'], ['cv'])
        self.assertNotIn('name', store.get('groups', JID_A))
        self.assertNotIn('memberAccounts', store.get('groups', JID_A))
        self.assertEqual(len(store.commits), 1)
        self.assertEqual([row[0] for row in store.commits[0]], ['groups', 'audit'])
        with self.assertRaises(operator_writer.WriteRefused):
            operator_writer.write_group_batch([change], 'Operator', self.env, store=store)
        self.assertEqual(len(store.commits), 1)
        self.assertFalse(store.in_transaction)

    def test_campaign_creation_accepts_never_saved_discovered_groups(self):
        import console_campaigns
        store = MemoryStore()
        del store.docs['groups'][JID_A]
        inventory(self.temp.name, [JID_A, JID_B], now=self.now)
        console_campaigns.create(payload(), store, env={**ENV, **self.env}, verify=lambda *a: None, reconcile=lambda *a: None)
        self.assertEqual(store.get('groups', JID_A)['promos'], ['demo'])
        self.assertNotIn('name', store.get('groups', JID_A))
        self.assertEqual(len(store.commits), 1)

    def test_membership_disappearing_before_batch_commit_makes_no_writes(self):
        store = MemoryStore()
        inventory(self.temp.name, [JID_A], now=self.now)
        original = group_roster.resolve
        calls = []
        def read(*args, **kwargs):
            calls.append(True)
            if len(calls) == 2:
                inventory(self.temp.name, [], now=self.now)
            return original(*args, **kwargs)
        with patch.object(group_roster, 'resolve', side_effect=read), self.assertRaises(operator_writer.WriteRefused):
            operator_writer.write_group_batch([{'id': JID_A, 'fields': {'note': 'changed'}}], 'Operator', self.env, store=store)
        self.assertEqual(store.commits, [])

    def test_disconnect_during_spacing_drops_next_send_without_a_receipt(self):
        import io
        import promo_broadcast
        self.membership['groups'] = {jid: {'promos': ['demo']} for jid in (JID_A, JID_B)}
        inventory(self.temp.name, [JID_A, JID_B], now=self.now)
        live, _ = self.read()
        source = {'enabled': True, 'membership': live, 'savedMembership': self.membership,
                  'switches': {'demo': True}, 'doc': promo_membership.targets_payload(live, 'demo')}
        image = Path(self.temp.name) / 'ad.png'
        image.write_bytes(b'image')
        state = str(Path(self.temp.name) / 'sent.json')
        def spacing(_):
            inventory(self.temp.name, [], now=self.now)
        with patch.dict(os.environ, self.env), patch('sys.stdout', io.StringIO()), \
             patch.object(promo_broadcast, 'send_ad', return_value=(True, 'sent')) as send:
            result = promo_broadcast.broadcast(text='Offer', image=str(image), state_file=state,
                promo_name='demo', resolve_config=lambda _: source, caps=None, argv=[], start_jitter=0,
                send_delay=0, sleep=spacing, account_status=lambda accounts: {a: True for a in accounts})
        self.assertEqual(result, 0)
        self.assertEqual(send.call_count, 1)
        self.assertEqual(set(json.loads(Path(state).read_text())['sent']), {JID_A})

    def test_send_failover_recomputes_account_and_number_without_duplicate_posts(self):
        import io
        import promo_broadcast
        self.membership['groups'] = {jid: {'promos': ['demo'], 'account': 'ads'} for jid in (JID_A, JID_B)}
        inventory(self.temp.name, [JID_A, JID_B], 'ads', self.now)
        inventory(self.temp.name, [JID_A, JID_B], 'default', self.now)
        live, _ = self.read()
        source = {'enabled': True, 'membership': live, 'savedMembership': self.membership,
                  'switches': {'demo': True}, 'doc': promo_membership.targets_payload(live, 'demo')}
        image = Path(self.temp.name) / 'ad.png'
        image.write_bytes(b'image')
        state = str(Path(self.temp.name) / 'sent.json')
        def spacing(_):
            inventory(self.temp.name, [], 'ads', self.now)
        with patch.dict(os.environ, self.env), patch('sys.stdout', io.StringIO()), \
             patch.object(promo_broadcast, 'send_ad', return_value=(True, 'sent')) as send:
            result = promo_broadcast.broadcast(text='Offer {bot_number}', image=str(image), state_file=state,
                promo_name='demo', resolve_config=lambda _: source, caps=None, argv=[], start_jitter=0,
                send_delay=0, sleep=spacing, account_status=lambda accounts: {a: True for a in accounts})
            self.assertEqual(result, 0)
            self.assertEqual([call.kwargs['account'] for call in send.call_args_list], ['ads', 'default'])
            self.assertIn('123', send.call_args_list[0].args[1])
            self.assertIn('456', send.call_args_list[1].args[1])
            promo_broadcast.broadcast(text='Offer', image=str(image), state_file=state,
                promo_name='demo', resolve_config=lambda _: source, caps=None, argv=[], start_jitter=0,
                send_delay=0, sleep=lambda _: None, account_status=lambda accounts: {a: True for a in accounts})
            self.assertEqual(send.call_count, 2)


if __name__ == '__main__':
    unittest.main()
