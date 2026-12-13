# Appended to preflight.py's and ha.py's definitions: the same private,
# authenticated client and SHA-512 crypt hashing, for a default-site admin.


def ops_probe(payload):
    # Reuse the client's authenticated prelude; read only the ops admin account.
    return javascript(payload).split('const ha=')[0] + (
        f'const ops=u.admin.findOne({{name:{json.dumps(payload["ops_admin_username"])}}});\n'
        'const site=u.site.findOne({name:"default"});\n'
        'const privileges=ops && site ? u.privilege.find({'
        'admin_id:{$in:[ops._id,ops._id.toString()]},site_id:{$in:[site._id,site._id.toString()]}}).toArray() : [];\n'
        'print("OPS_UNIFI="+JSON.stringify({opts:opts.parsed,ops:ops,site:!!site,privileges:privileges,'
        'site_access:privileges.some(p=>typeof p.admin_id==="string"&&typeof p.site_id==="string")}));\n'
    )


def ops_pending(state, payload):
    ops = state['ops']
    return (
        not isinstance(ops, dict)
        or not matches_password(payload['ops_admin_password'], ops.get('x_shadow', ''))
        or state.get('site_access') is not True
        or not state['privileges']
        or any(p.get('role') != 'admin' or p.get('permissions') != [] for p in state['privileges'])
    )


def ops_javascript(payload, hashed):
    # As ha_javascript: IDs are kept, string foreign keys are canonical, and
    # only this account's default-site privileges are touched.
    return ops_probe(payload).split('const ops=')[0] + (
        'const site=u.site.findOne({name:"default"});\n'
        'if (!site) quit(25);\n'
        f'const hash={json.dumps(hashed)};\n'
        f'const username={json.dumps(payload["ops_admin_username"])};\n'
        'const ops=u.admin.findOne({name:username});\n'
        'if (!ops) u.admin.insertOne({name:username,email:username+"@local",last_site_name:"default",'
        'time_created:NumberLong(Date.now().toString()),x_shadow:hash});\n'
        'else if(ops.x_shadow!==hash) u.admin.updateOne({_id:ops._id},{$set:{x_shadow:hash}});\n'
        'const user=u.admin.findOne({name:username});\n'
        'const query={admin_id:{$in:[user._id,user._id.toString()]},'
        'site_id:{$in:[site._id,site._id.toString()]}};\n'
        'const canonical={admin_id:user._id.toString(),site_id:site._id.toString()};\n'
        'const existing=u.privilege.findOne(query);\n'
        'if(!existing) u.privilege.insertOne({...canonical,role:"admin",permissions:[]});\n'
        'else {u.privilege.updateMany(query,{$set:{role:"admin",permissions:[]}});\n'
        'if(u.privilege.countDocuments(canonical)===0) '
        'u.privilege.updateOne({_id:existing._id},{$set:canonical});}\n'
        'print("OPS_UNIFI="+JSON.stringify({changed:true}));\n'
    )


def ops_state(payload, script):
    global javascript
    original = javascript
    try:
        javascript = lambda payload: script
        return mongodb_state(payload)
    finally:
        javascript = original


def ops_main(mode, payload):
    if not payload['create_ops_admin_user']:
        print('current')
        return
    state = ops_state(payload, ops_probe(payload))
    require(state['opts'].get('security', {}).get('authorization') == 'enabled', 'mongodb_auth_config_drift')
    if not state['site']:
        print('no-site')
        return
    dirty = ops_pending(state, payload)
    if mode == 'check':
        print('pending' if dirty else 'current')
    elif mode == 'apply':
        if dirty:
            hashed = password_hash(payload['ops_admin_password'], (state['ops'] or {}).get('x_shadow', ''))
            ops_state(payload, ops_javascript(payload, hashed))
        require(not ops_pending(ops_state(payload, ops_probe(payload)), payload), 'ops_admin_reconciliation_failed')
    else:
        raise ValueError('invalid mode')


try:
    ops_main(sys.argv[1], json.load(sys.stdin))
except Exception:
    print('UniFi ops admin reconciliation refused', file=sys.stderr)
    sys.exit(1)
