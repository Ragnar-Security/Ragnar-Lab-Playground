// ============ VM OPERATIONS ============

const IPV4_PATTERN = /^(25[0-5]|2[0-4]\d|1?\d?\d)(\.(25[0-5]|2[0-4]\d|1?\d?\d)){3}$/;
const DEFAULT_RDP_PORT = 3389;

// Build the Connect cell. RDP templates get a copyable mstsc command, a
// generated .rdp file, and the username; everything else keeps the SSH-only
// presentation it has always had. The cell offers an action only when the
// destination is a real address, the port is valid, and no field can break
// the line-oriented .rdp file.
function connectCell(vm) {
  if (!vm.connect || vm.connect.protocol !== 'rdp') return '<td>SSH</td>';
  // A control character in any raw field could add a directive to the
  // line-oriented .rdp file. Check the raw values before any trim or coercion.
  const rawFields = [vm.ip_address, vm.connect.port, vm.connect.username];
  if (rawFields.some(v => v !== undefined && v !== null && /[\x00-\x1f\x7f]/.test(String(v)))) {
    return '<td><span class="text-danger">unavailable: a connection field has a control character</span></td>';
  }
  const ip = (vm.ip_address || '').split(',')[0].trim();
  if (ip === 'CONFIG ERROR') {
    return '<td><span class="text-danger">unavailable: VM configuration error</span></td>';
  }
  if (/x/i.test(ip) && !IPV4_PATTERN.test(ip)) {
    return '<td><em>address hidden for this lab</em></td>';
  }
  if (!IPV4_PATTERN.test(ip)) return '<td><em>waiting for boot&hellip;</em></td>';

  const portValue = vm.connect.port === undefined || vm.connect.port === null
    ? DEFAULT_RDP_PORT : Number(vm.connect.port);
  if (!Number.isInteger(portValue) || portValue < 1 || portValue > 65535) {
    return '<td><span class="text-danger">unavailable: invalid RDP port in template</span></td>';
  }
  const target = portValue === DEFAULT_RDP_PORT ? ip : `${ip}:${portValue}`;
  const user = String(vm.connect.username || 'student');
  const cmd  = `mstsc /v:${target}`;
  const userHtml = `<div class="muted">user: <code>${escapeHtml(user)}</code></div>`;

  // redirectdrives: expiry deletes the VM, so \\tsclient\ is how work survives.
  const rdp = [
    'full address:s:' + target,
    'username:s:' + user,
    'redirectdrives:i:1',
    'audiomode:i:2',
    'authentication level:i:2',
    'screen mode id:i:2'
  ].join('\r\n');
  const href = 'data:application/x-rdp;charset=utf-8,' + encodeURIComponent(rdp);
  // Three affordances, in the order a student should reach for them.
  //
  // `.rdp` first, because it needs no typing at all: it carries the address
  // AND the username. Then "copy address", which is what belongs in the
  // Computer box of an already-open Remote Desktop window. Then "copy
  // command", for a Run box or a terminal.
  //
  // Both copy buttons exist because one of them used to be alone and it
  // copied the whole `mstsc /v:...` command. Pasted into the Computer box
  // that fails, and typing the address by hand produced `192.0.2.224`
  // from `192.0.2.24`. Remote Desktop reports only "can't connect", which
  // sends the reader looking at the VM instead of at the address.
  return `<td>
    <a class="rdp-download" download="lab.rdp" href="${href}">open .rdp</a>
    <button class="btn btn-sm btn-outline-light btn-copy" data-copy="${escapeHtml(target)}">copy address</button>
    <button class="btn btn-sm btn-outline-light btn-copy" data-copy="${escapeHtml(cmd)}">copy command</button>
    <div class="muted"><code>${escapeHtml(cmd)}</code></div>
    ${userHtml}
    <div><a href="#" class="rdp-help small"
            data-address="${escapeHtml(target)}"
            data-user="${escapeHtml(user)}">how do I connect?</a></div>
  </td>`;
}

// One delegated listener serves every copy button; the text comes from a
// data attribute, so it never passes through inline script.
document.addEventListener('click', function(event) {
  const button = event.target.closest('.btn-copy');
  if (button) navigator.clipboard.writeText(button.dataset.copy);
});

// "how do I connect?" opens one shared modal, filled with THIS row's address
// and user. A student who has never used RDP needs the client named and the
// steps spelled out, and the address has to be the one they actually have.
// Values travel in data attributes and are written with textContent, so a
// hostile field cannot become markup.
document.addEventListener('click', function(event) {
  const link = event.target.closest('.rdp-help');
  if (!link) return;
  event.preventDefault();

  // The same modal opens from two places. From My Labs the row knows its
  // address. From the Create panel the VM does not exist yet, so say where
  // the address will appear instead of showing an empty box.
  const address = link.dataset.address || '';
  const user    = link.dataset.user || 'student';
  const shown   = address || 'shown in the Connect column once the lab is running';

  const addrEl = document.getElementById('rdpHelpAddress');
  const userEl = document.getElementById('rdpHelpUser');
  if (addrEl) addrEl.textContent = shown;
  if (userEl) userEl.textContent = user;
  // The Linux example needs something runnable-looking either way.
  const cmdAddress = address || 'ADDRESS';
  document.querySelectorAll('.rdp-help-address').forEach(el => { el.textContent = cmdAddress; });
  document.querySelectorAll('.rdp-help-user').forEach(el => { el.textContent = user; });

  const el = document.getElementById('rdpHelpModal');
  if (el && window.bootstrap) bootstrap.Modal.getOrCreateInstance(el).show();
});

const CLOUD_NAMES = { aws: 'AWS', gcp: 'Google Cloud' };

// A machine's size in words, from the values the portal has: memory and cores
// on Proxmox, the provider's machine type on a cloud. '' when it has none.
function machineSize(machine) {
    const parts = [];
    if (machine.machine_type) parts.push(machine.machine_type);
    if (machine.memory) parts.push(`${machine.memory}MB RAM`);
    if (machine.cores) parts.push(`${machine.cores} core${machine.cores > 1 ? 's' : ''}`);
    return parts.join(', ');
}

// Where a machine runs and its size: "QEMU, 2048MB RAM, 1 core" or
// "Google Cloud, e2-medium".
function machineDetails(machine) {
    const type = machine.type ? CLOUD_NAMES[machine.type] || machine.type.toUpperCase() : '';
    return [type, machineSize(machine)].filter(Boolean).join(', ');
}

// Load deployment groups
function loadDeploymentGroups(retryCount = 0) {
    console.log('Loading deployment groups...');
    const deploymentGroupSelect = document.getElementById('deployment_group');

    fetch('/templates')
    .then(response => response.json())
    .then(data => {
        console.log('Deployment groups response:', data);
        if (data.success && data.deployment_groups && data.deployment_groups.length > 0) {
            deploymentGroupSelect.innerHTML = '<option value="">-- Select a deployment group --</option>';
            deploymentGroupSelect.disabled = false;

            // Store deployment groups data for later use
            window.deploymentGroupsData = {};

            data.deployment_groups.forEach(group => {
                const option = document.createElement('option');
                option.value = group.display_name;
                option.textContent = `${group.display_name} (${group.template_count} VM${group.template_count > 1 ? 's' : ''})`;
                deploymentGroupSelect.appendChild(option);

                // Store group data
                window.deploymentGroupsData[group.display_name] = group;
            });

            console.log(`Loaded ${data.deployment_groups.length} deployment groups`);

            // Add change event listener to show deployment details (only once)
            if (!deploymentGroupSelect.dataset.listenerAdded) {
                deploymentGroupSelect.addEventListener('change', function() {
                    const selectedGroup = this.value;
                    const detailsDiv = document.getElementById('deployment-details');
                    const descriptionDiv = document.getElementById('deployment-description');
                    const templatesDiv = document.getElementById('deployment-templates');

                    if (selectedGroup && window.deploymentGroupsData[selectedGroup]) {
                        const group = window.deploymentGroupsData[selectedGroup];

                        // Show description
                        descriptionDiv.innerHTML = `<p class="mb-2">${escapeHtml(group.description || 'No description')}</p>`;

                        // Show templates list
                        let templatesHTML = '<strong>VMs to be created:</strong><ul class="mt-1 mb-0">';
                        group.templates.forEach((template, index) => {
                            const vmLabel = template.name || `vm${index + 1}`;
                            // A lab with a deploy order runs on one of several backends,
                            // and Proxmox may have its own name for the machine.
                            const details = [machineDetails(template),
                                ...(template.alternatives || []).map(other => machineDetails(other)
                                    + (other.name !== template.name ? `, named ${other.name}` : '')),
                            ].filter(Boolean).join('; or ');
                            templatesHTML += `<li><code>${escapeHtml(vmLabel)}</code>${details ? ` (${escapeHtml(details)})` : ''}</li>`;
                        });
                        templatesHTML += '</ul>';

                        // An RDP lab needs a word about HOW to reach it, at the
                        // moment the student selects it. The Connect column only
                        // appears once the VM is running, and a student reading
                        // this panel has not got there yet.
                        const rdpTemplate = group.templates.find(
                            t => t.connect && t.connect.protocol === 'rdp');
                        if (rdpTemplate) {
                            const who = escapeHtml(String(rdpTemplate.connect.username || 'student'));
                            // VPN_MODE=none: students are already on the course network.
                            const reach = document.body.dataset.vpnMode === 'none'
                                ? 'It works from the course network.'
                                : 'You must be on the course VPN.';
                            templatesHTML += `
                              <div class="mt-2 small">
                                <i class="bi bi-display"></i>
                                This is a <strong>Windows desktop</strong>. You reach it with
                                Remote Desktop, signing in as <code>${who}</code>.
                                ${reach}
                                Once it starts, use the <strong>Connect</strong> column in
                                <strong>My Labs</strong> below.
                                <a href="#" class="rdp-help" data-address="" data-user="${who}">Read how to connect</a>.
                              </div>`;
                        }
                        templatesDiv.innerHTML = templatesHTML;

                        detailsDiv.style.display = 'block';

                        toggleAdminGroupModeFields(group);
                    } else {
                        detailsDiv.style.display = 'none';
                        toggleAdminGroupModeFields(null);
                    }
                });
                deploymentGroupSelect.dataset.listenerAdded = 'true';
            }
        } else {
            deploymentGroupSelect.innerHTML = '<option value="">No deployment groups available</option>';
            deploymentGroupSelect.disabled = true;
            console.warn('No deployment groups found:', data);
        }
    })
    .catch(error => {
        console.error('Error loading deployment groups:', error);
        deploymentGroupSelect.innerHTML = '<option value="">Error loading - retrying...</option>';
        deploymentGroupSelect.disabled = true;

        // Auto-retry up to 3 times with 10 second delay
        if (retryCount < 3) {
            console.log(`Retrying in 10 seconds... (attempt ${retryCount + 1}/3)`);
            setTimeout(() => loadDeploymentGroups(retryCount + 1), 10000);
        } else {
            deploymentGroupSelect.innerHTML = '<option value="">Failed to load deployment groups</option>';
        }
    });
}

// Why an administrator cannot launch this group lab just for themselves, or ''.
// The server decides again.
function selfLaunchObstacle(group) {
    const user = window.currentUser;
    if (!group.self_launch) return 'This lab needs a student group.';
    if (user.entry_vlan_tag == null || user.internal_vlan_tag == null) {
        return 'Your account has no lab networks of its own.';
    }
    return '';
}

// The administrator's choice on the launch form: 'group', 'me', or '' while
// nothing is chosen.
function deployFor() {
    return ['group', 'me'].find(value => document.getElementById(`deploy_for_${value}`).checked) || '';
}

function showGroupPicker() {
    document.getElementById('admin-group-picker').style.display = deployFor() === 'group' ? '' : 'none';
}

['group', 'me'].forEach(value =>
    document.getElementById(`deploy_for_${value}`).addEventListener('change', showGroupPicker));

// Ask an administrator who a group-mode lab is for. Every lab starts without
// an answer: a choice made for one lab must not decide where the next one runs.
// For everyone else the block stays hidden.
function toggleAdminGroupModeFields(group) {
    const block = document.getElementById('admin-group-mode-fields');
    const slugSelect = document.getElementById('admin_group_slug');
    const forMe = document.getElementById('deploy_for_me');
    document.getElementById('deploy_for_group').checked = false;
    forMe.checked = false;
    slugSelect.value = '';
    showGroupPicker();
    const isAdmin = !!(window.currentUser && window.currentUser.is_admin);
    if (!isAdmin || !group || !group.group_mode) {
        block.style.display = 'none';
        return;
    }
    block.style.display = '';
    const obstacle = selfLaunchObstacle(group);
    forMe.disabled = obstacle !== '';
    document.getElementById('deploy_for_me_note').textContent = obstacle
        || 'It runs under your account, on your own networks. Only administrators see it.';
    if (slugSelect.dataset.populated === 'true') return;
    fetch('/admin/groups')
        .then(r => r.json())
        .then(data => {
            const groups = (data && data.groups) || [];
            slugSelect.innerHTML = '<option value="">-- Select a student group --</option>'
                + groups.map(g => `<option value="${escapeHtml(g.name)}">${escapeHtml(g.display_name)} (${escapeHtml(g.name)})</option>`).join('');
            slugSelect.dataset.populated = 'true';
        })
        .catch(err => console.error('Failed to load student groups:', err));
}

// Create VM Form
document.getElementById('create-form').addEventListener('submit', function(e) {
    e.preventDefault();

    const deploymentGroupSelect = document.getElementById('deployment_group');
    const deploymentGroup = deploymentGroupSelect.value;

    if (!deploymentGroup) {
        showMessage('create-result', '<strong>Error:</strong> Please select a deployment group', 'error');
        return;
    }

    // An administrator says who a group-mode lab is for.
    const asksWhoFor = document.getElementById('admin-group-mode-fields').style.display !== 'none';
    const choice = deployFor();
    const groupSlug = document.getElementById('admin_group_slug').value;
    if (asksWhoFor && (!choice || (choice === 'group' && !groupSlug))) {
        showMessage('create-result', `<strong>Error:</strong> ${choice
            ? 'Choose the student group this lab is for.'
            : 'Choose who this lab is for: a student group, or just you.'}`, 'error');
        return;
    }

    // Get group details for display
    const group = window.deploymentGroupsData[deploymentGroup];
    const vmCount = group ? group.template_count : 1;

    // Show progress message
    const resultDiv = document.getElementById('create-result');
    resultDiv.innerHTML = `<div class="alert alert-info">
        <div class="d-flex align-items-center">
            <div class="spinner-border spinner-border-sm me-2" role="status">
                <span class="visually-hidden">Creating...</span>
            </div>
            <div>
                <strong>Creating ${escapeHtml(vmCount)} VM${vmCount > 1 ? 's' : ''}...</strong><br>
                <small>This may take 1-3 minutes per VM. Please wait while the VMs are created, started, and configured.</small>
            </div>
        </div>
    </div>`;

    const formData = new FormData();
    formData.append('deployment_group', deploymentGroup);
    if (asksWhoFor) {
        formData.append('deploy_for', choice);
        if (choice === 'group') formData.append('group_slug', groupSlug);
    }

    submitDeployment(formData);
});

function submitDeployment(formData) {
    fetch('/create', {
        method: 'POST',
        body: formData
    })
    .then(response => response.json())
    .then(data => {
        if (data.already_deployed) {
            // The lab runs already; nothing was created.
            showMessage('create-result', escapeHtml(data.message), 'success');
        } else if (data.success) {
            let message = `
                <strong>VM(s) Created Successfully!</strong><br>
                <small>Deployment Group: <code>${escapeHtml(data.deployment_group)}</code></small><br>
                <small>Total VMs: <code>${escapeHtml(data.vm_count)}</code></small><br>
                <small class="text-info"><i class="bi bi-info-circle"></i> VMs are starting up. IP addresses will be available shortly.</small><br>
                <hr class="my-2">
            `;

            // Add details for each VM
            if (data.vms && data.vms.length > 0) {
                message += '<strong>VMs Created:</strong><ul class="mb-0 mt-1">';
                data.vms.forEach(vm => {
                    message += `<li><strong>${escapeHtml(vm.template_name)}:</strong> `;
                    message += `VM ID <code>${escapeHtml(vm.vm_id)}</code>, `;
                    message += `Name <code>${escapeHtml(vm.vm_name)}</code>`;
                    if (vm.ip_address) {
                        message += `, IP <code>${escapeHtml(vm.ip_address)}</code>`;
                    }
                    message += `</li>`;
                });
                message += '</ul>';
            }

            showMessage('create-result', message, 'success');
            document.getElementById('create-form').reset();
            document.getElementById('deployment-details').style.display = 'none';
            toggleAdminGroupModeFields(null);
            loadDeploymentGroups(); // Reload deployment groups
        } else if (data.replacement_available) {
            // The student's lab is on a backend that is down. A second machine
            // starts only if they ask for it here.
            showMessage('create-result', `${escapeHtml(data.error)}<br>
                <button type="button" class="btn btn-warning btn-sm mt-2" id="start-replacement">Start a replacement</button>`, 'warning');
            document.getElementById('start-replacement').addEventListener('click', function() {
                // Good for exactly the labs named in the question above.
                formData.set('replacement_confirmation', data.replacement_confirmation);
                showLoading('create-result');
                submitDeployment(formData);
            });
        } else {
            showMessage('create-result', `<strong>Error:</strong> ${escapeHtml(data.error)}`, 'error');
        }
    })
    .catch(() => {
        // No answer is not a refusal: the server may still be deploying.
        showMessage('create-result', '<strong>Connection lost.</strong> Your lab may still be starting. Check <strong>My Labs</strong> in a few minutes before you deploy it again.', 'warning');
    });
}

// List requests can be answered out of order; only the newest one draws.
let listRequests = 0;

// List VMs - unified My Labs view with inline actions
function loadVMList() {
    const request = ++listRequests;
    showLoading('my-labs-content');

    fetch('/list')
    .then(response => response.json())
    .then(data => {
        if (request !== listRequests) return;
        clearCountdownTimers();
        if (data.success) {
            const students = data.students;
            if (students.length === 0) {
                // One empty answer does not show that a lab being checked is gone.
                if (destroyChecks.size) {
                    document.getElementById('my-labs-content').innerHTML = `<div class="alert alert-info" role="status">${DESTROY_CHECKING}</div>`;
                    return;
                }
                document.getElementById('my-labs-content').innerHTML = `
                    <div class="text-center py-5">
                        <i class="bi bi-display" style="font-size: 3rem; color: #ccc;"></i>
                        <p class="mt-3 text-muted">No active labs. Go to <strong>Launch Lab</strong> to deploy a new environment.</p>
                    </div>`;
                return;
            }

            let html = '';
            students.forEach(student => {
                student.deployment_groups.forEach(group => {
                    const isExpired = group.time_remaining_seconds <= 0;
                    const isLow = group.time_remaining_seconds > 0 && group.time_remaining_seconds < 3600;
                    const timerClass = isExpired ? 'bg-danger' : (group.time_remaining_seconds < 600 ? 'bg-danger' : group.time_remaining_seconds < 1800 ? 'bg-warning text-dark' : 'bg-success');

                    html += `
                    <div class="lab-card mb-4">
                        <div class="lab-card-header">
                            <div>
                                <h5 class="mb-1">${escapeHtml(group.group_name)}</h5>
                                <span class="lab-meta">
                                    <i class="bi bi-person"></i> ${escapeHtml(student.student_name)}
                                    <span class="mx-2">&middot;</span>
                                    <i class="bi bi-hdd"></i> ${escapeHtml(group.vm_count)} VM${group.vm_count > 1 ? 's' : ''}
                                </span>
                            </div>
                            <div class="d-flex align-items-center gap-2">
                                ${group.replaced ? '' : group.game_managed_expiry
                                    ? '<span class="badge bg-secondary fs-6">Until the game ends</span>'
                                    : isExpired
                                        ? '<span class="badge bg-danger fs-6">EXPIRED</span>'
                                        : `<span class="countdown-timer badge ${timerClass} fs-6" data-remaining="${escapeHtml(group.time_remaining_seconds)}">...</span>`
                                }
                                ${group.replaced
                                    ? '<span class="badge bg-secondary">Replaced</span>'
                                    : group.read_only
                                    // Staff manage this lab: the server refuses Extend and Destroy from this user.
                                    ? '<span class="badge bg-secondary">Managed by staff</span>'
                                    : `<button class="btn btn-sm btn-warning extend-lab-btn" data-group="${escapeHtml(group.group_name)}" data-student="${escapeHtml(student.student_name)}" data-scope="${escapeHtml(group.deployment_scope)}" data-group-id="${escapeHtml(group.group_id)}" ${!isLow && !isExpired ? 'disabled' : ''}>
                                    <i class="bi bi-clock"></i> Extend
                                </button>
                                <button class="btn btn-sm btn-danger destroy-lab-btn" data-group="${escapeHtml(group.group_name)}" data-student="${escapeHtml(student.student_name)}" data-scope="${escapeHtml(group.deployment_scope)}" data-group-id="${escapeHtml(group.group_id)}">
                                    <i class="bi bi-trash"></i> Destroy
                                </button>`
                                }
                            </div>
                        </div>
                        <div class="lab-card-body">
                            ${group.unreachable
                                ? `<div class="alert alert-warning py-2">${escapeHtml(group.unreachable)} cannot be reached right now${group.replaced ? '.' : ', so the state of this lab is unknown. The lab is still yours: reload this page later.'}</div>`
                                : ''}
                            ${group.replaced
                                ? '<p class="text-muted small">You started a replacement for this lab. It is deleted as soon as its backend is back.</p>'
                                : ''}
                            ${group.access_note ? `<p class="small mb-2">${escapeHtml(group.access_note)}</p>` : ''}
                            <table class="table table-sm table-hover mb-0">
                                <thead>
                                    <tr><th>VM Name</th><th>VMID</th><th>Type</th><th>Node</th><th>IP Address</th><th>Connect</th><th>Resources</th></tr>
                                </thead>
                                <tbody>`;

                    group.vms.forEach(vm => {
                        let ipDisplay;
                        if (!vm.ip_address || vm.ip_address === '-') {
                            ipDisplay = '<span class="text-muted">-</span>';
                        } else if (vm.is_entry_point) {
                            ipDisplay = escapeHtml(vm.ip_address);
                        } else {
                            ipDisplay = `<span class="text-warning" title="Internal IP">${escapeHtml(vm.ip_address)} <small>(internal)</small></span>`;
                        }
                        const hasConfigIssues = vm.has_config_issues || vm.status === 'error';
                        const rowClass = hasConfigIssues ? 'table-danger' : '';
                        const statusBadge = hasConfigIssues
                            ? '<span class="badge bg-danger ms-2"><i class="bi bi-exclamation-triangle"></i> CONFIG ERROR</span>'
                            : '';

                        html += `
                                    <tr class="${rowClass}">
                                        <td><code>${escapeHtml(vm.name)}</code>${statusBadge}</td>
                                        <td><code>${escapeHtml(vm.vmid)}</code></td>
                                        <td><span class="badge bg-info">${escapeHtml(CLOUD_NAMES[vm.type] || vm.type.toUpperCase())}</span></td>
                                        <td>${escapeHtml(vm.node)}</td>
                                        <td>${ipDisplay}</td>
                                        ${connectCell(vm)}
                                        <td><small>${escapeHtml(machineSize(vm) || '-')}</small></td>
                                    </tr>`;
                    });

                    html += `
                                </tbody>
                            </table>
                        </div>
                    </div>`;
                });
            });

            document.getElementById('my-labs-content').innerHTML = html;
            startCountdownTimers();
            showDestroyChecks();

            // Attach extend handlers
            document.querySelectorAll('.extend-lab-btn').forEach(btn => {
                btn.addEventListener('click', function() {
                    const group = this.dataset.group;
                    const student = this.dataset.student;
                    if (!confirm('Extend all VMs in "' + group + '"?')) return;
                    const formData = new FormData();
                    formData.append('deployment_group', group);
                    formData.append('student_name', student);
                    // A student's own lab and their group's lab can share a
                    // name, as can an old group's lab and the current one's;
                    // scope and group id tell /extend which one this card is.
                    formData.append('deployment_scope', this.dataset.scope);
                    formData.append('group_id', this.dataset.groupId);
                    this.disabled = true;
                    this.innerHTML = '<span class="spinner-border spinner-border-sm"></span> Extending...';
                    fetch('/extend', { method: 'POST', body: formData })
                        .then(r => r.json())
                        .then(data => {
                            if (data.success) {
                                setTimeout(loadVMList, 1000);
                            } else {
                                alert('Error: ' + (data.error || 'Unknown error'));
                                this.disabled = false;
                                this.innerHTML = '<i class="bi bi-clock"></i> Extend Time';
                            }
                        })
                        .catch(() => {
                            // The list shows whether the server extended the lab.
                            showLabsNotice('Connection lost while extending. Check the remaining time below.');
                            setTimeout(loadVMList, LAB_CHECK_INTERVAL_MS);
                        });
                });
            });

            // Attach destroy handlers
            document.querySelectorAll('.destroy-lab-btn').forEach(btn => {
                btn.addEventListener('click', function() {
                    const group = this.dataset.group;
                    const student = this.dataset.student;
                    if (!confirm('DESTROY all VMs in "' + group + '"? This cannot be undone!')) return;
                    const formData = new FormData();
                    formData.append('deployment_group', group);
                    formData.append('student_name', student);
                    // Same identification as Extend: a click on one card
                    // must never destroy a same-named lab on another.
                    formData.append('deployment_scope', this.dataset.scope);
                    formData.append('group_id', this.dataset.groupId);
                    this.disabled = true;
                    this.innerHTML = '<span class="spinner-border spinner-border-sm"></span> Destroying...';
                    fetch('/destroy', { method: 'POST', body: formData })
                        .then(r => r.json())
                        .then(data => {
                            if (data.success) {
                                setTimeout(loadVMList, 1000);
                            } else {
                                alert('Error: ' + (data.error || 'Unknown error'));
                                this.disabled = false;
                                this.innerHTML = '<i class="bi bi-trash"></i> Destroy Lab';
                            }
                        })
                        .catch(() => checkDestroyed(this.dataset));
                });
            });
        } else {
            showMessage('my-labs-content', '<strong>Error:</strong> ' + escapeHtml(data.error), 'error');
        }
    })
    .catch(error => {
        if (request !== listRequests) return;
        clearCountdownTimers();
        showMessage('my-labs-content', '<strong>Error:</strong> ' + escapeHtml(error.message), 'error');
    });
}

// Refresh button handler for My Labs
document.addEventListener('DOMContentLoaded', function() {
    const refreshBtn = document.getElementById('refresh-labs');
    if (refreshBtn) {
        refreshBtn.addEventListener('click', loadVMList);
    }
});

// ============ LOST CONNECTIONS ============

// The server finishes a request even when the browser drops the connection, so
// a missing answer says nothing about what happened. Nothing here sends a POST
// again.
const LAB_CHECK_INTERVAL_MS = 5000;
const LAB_CHECK_LIMIT_MS = 3 * 60 * 1000;
// A check that never answers must not hold the Destroy button for ever.
const LAB_CHECK_TIMEOUT_MS = 30000;
// /list leaves a machine out the first time the server misses it, so one
// answer without the lab does not show that it is gone.
const LAB_GONE_CHECKS = 3;
const DESTROY_CHECKING = 'Connection lost. Checking whether the lab was destroyed...';

// The labs whose /destroy got no answer and that are still being checked. Kept
// apart from the cards, which every loading of the list replaces.
const destroyChecks = new Set();

// The four values that /destroy names a lab by, as a button's dataset has them.
function labKey(lab) {
    return JSON.stringify([lab.group, lab.student, lab.scope, lab.groupId]);
}

// Whether /list shows the lab `key`: true or false, or null when /list does not
// say.
function isLabListed(key) {
    return fetch('/list', { signal: AbortSignal.timeout?.(LAB_CHECK_TIMEOUT_MS) })
        .then(response => response.json())
        .then(data => data.success
            ? data.students.some(student => student.deployment_groups.some(group => key === labKey({
                group: group.group_name,
                student: student.student_name,
                scope: group.deployment_scope,
                groupId: String(group.group_id ?? ''),
            })))
            : null)
        .catch(() => null);
}

// The Destroy buttons now on the page for the lab `key`.
function destroyButtons(key) {
    return Array.from(document.querySelectorAll('.destroy-lab-btn'))
        .filter(button => labKey(button.dataset) === key);
}

// A note at the top of one lab card. Rendering the list again removes it.
function showCardNotice(button, type, text) {
    const body = button.closest('.lab-card').querySelector('.lab-card-body');
    if (!body.querySelector('.lab-notice')) {
        body.insertAdjacentHTML('afterbegin', '<div class="lab-notice" role="status"></div>');
    }
    const notice = body.querySelector('.lab-notice');
    notice.className = `lab-notice alert alert-${type} py-2`;
    notice.textContent = text;
}

// Holds Destroy on the cards of the labs being checked.
function showDestroyChecks() {
    destroyChecks.forEach(key => destroyButtons(key).forEach(button => {
        button.disabled = true;
        showCardNotice(button, 'info', DESTROY_CHECKING);
    }));
}

// After /destroy got no answer: watch the list until the lab stays out of it.
function checkDestroyed(lab) {
    const key = labKey(lab);
    if (destroyChecks.has(key)) return;
    destroyChecks.add(key);
    showDestroyChecks();

    const name = lab.group;
    const deadline = Date.now() + LAB_CHECK_LIMIT_MS;
    let misses = 0;
    const check = () => isLabListed(key).then(listed => {
        // A failed check says nothing, so it leaves the count as it is.
        if (listed !== null) misses = listed ? 0 : misses + 1;
        if (misses === LAB_GONE_CHECKS) {
            destroyChecks.delete(key);
            showLabsNotice(`The lab <strong>${escapeHtml(name)}</strong> is no longer listed.`);
            loadVMList();
        } else if (Date.now() < deadline) {
            setTimeout(check, LAB_CHECK_INTERVAL_MS);
        } else {
            endDestroyCheck(key, listed);
        }
    });
    setTimeout(check, LAB_CHECK_INTERVAL_MS);
}

// The limit passed without the lab being seen to go: hand Destroy back.
function endDestroyCheck(key, listed) {
    destroyChecks.delete(key);
    const text = listed
        ? 'Connection lost. The lab is still listed, so you can try Destroy again.'
        : 'Connection lost. Could not confirm that the lab was destroyed. Reload My Labs to see, or try Destroy again.';
    const buttons = destroyButtons(key);
    buttons.forEach(button => {
        showCardNotice(button, 'warning', text);
        button.disabled = false;
        button.innerHTML = '<i class="bi bi-trash"></i> Destroy';
    });
    if (buttons.length === 0) {
        showLabsNotice(text);
        loadVMList();
    }
}

// A note above My Labs that stays while the list below it is loaded again.
function showLabsNotice(message) {
    if (!document.getElementById('my-labs-notice')) {
        const holder = document.createElement('div');
        holder.id = 'my-labs-notice';
        document.getElementById('my-labs-content').before(holder);
        document.getElementById('refresh-labs').addEventListener('click', () => { holder.innerHTML = ''; });
    }
    showMessage('my-labs-notice', message, 'warning');
}
