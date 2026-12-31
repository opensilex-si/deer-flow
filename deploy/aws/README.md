# DeerFlow on AWS

One EC2 host runs the production Compose stack. Cloudflare Access protects the
public hostname, and a Cloudflare Tunnel connects it to the host. The security
group has no inbound rules. Models run on Amazon Bedrock through application
inference profiles. The site offers Claude Sonnet 5.6, Claude Haiku 5.5,
GPT-6.2 Sol, GPT-6.2 Astra and Kimi K3.1, and one daily spend cutoff covers all
five. `models.json` lists them with their prices: the site config, the IAM
policy and the spend meter come from that file. Replace `<hostname>` below with your public hostname.

## Claude thinking and compaction

The two Claude models think on their own, and each thinking block is bound to
everything sent before it. Compaction, a new day in an old chat or an edited
message rewrites that content. `models.json` asks Claude to drop the affected
blocks in that case
([`drop_block`](https://platform.claude.com/docs/en/build-with-claude/preserved-thinking/fix-bound-to-a-different-conversation)).
Without the setting the run fails with `Invalid signature in thinking block`.

The Claude entries also declare their context window. A model without one is
compacted at 32,000 tokens. With it, `max_trigger_tokens` in
`config.overlay.yaml` sets the point.

You can switch a chat to another model. The request to the new model leaves out
the reasoning that other models wrote, and the stored chat keeps it. An answer
with no recorded model keeps its reasoning only for a Claude model.

## Before you start

- An AWS account with access to the five models on Bedrock, and a default
  VPC (or set `VPC_ID` and `SUBNET_ID`).
- A Cloudflare zone with Zero Trust enabled.
- On your computer: AWS CLI v2, the
  [Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html),
  `curl`, `python3` and `cloudflared`. The owner scripts need `python3` 3.11 or
  newer and stop before any change without it.
- Two AWS identities. The **owner** has admin rights and runs `bootstrap-iam.sh`,
  `accept.sh breaker` and `breaker-reset.sh`. The **deploy role** runs everything
  else. Create it from `policies/deploy.json`, for example as an IAM Identity
  Center permission set. The policy assumes the region `us-east-1`.

Choose the identity in your shell, not in a file, so that the owner steps can use
another one:

```bash
export AWS_PROFILE=deerflow-deploy
```

Put the other settings in `deploy/aws/site.env`. Git ignores this file. A value
in it overrides your environment.

```bash
EXPECTED_ACCOUNT_ID=<12 digit account id>         # no script changes another account
REPO_URL=https://github.com/<owner>/<fork>.git   # the host clones this
REF=<full 40-character commit id>
INSTANCE_TYPE=t4g.xlarge                          # arm64, at creation, see "Instance size"
ALLOWED_EMAIL_DOMAIN=<domain>                    # accounts may use only this email domain
KNOWLEDGE_REPO=<owner>/<name>                    # optional, see "Company documents"
```

Owner steps read `EXPECTED_ACCOUNT_ID` too. In CloudShell, set it on the command
line.

Run the commands below from the repository root.

## Deploy

Owner steps need the owner identity, for example CloudShell or
`AWS_PROFILE=<owner profile>` in front of the command.

1. **Owner, AWS.** Review and run the one-time setup, for example in CloudShell:

   ```bash
   EXPECTED_ACCOUNT_ID=<account id> DAILY_CAP_USD=10 BUDGET_EMAIL=<address> \
     bash deploy/aws/bootstrap-iam.sh
   ```

   Then activate the `app` cost allocation tag in Billing. The script makes ten
   small paid model calls to prove that the spend meter counts them. The expected
   cost is about $0.07 and the ceiling is $0.50. Run it when nobody uses these
   models. See
   "What bootstrap does about spend".
2. **Owner, Cloudflare.** In Zero Trust, add a self-hosted Access application for
   `<hostname>` with a policy that allows your company email domain, and enable
   One-time PIN. Note the application's audience (AUD) tag and your team name.
   Do not create a DNS record yet. Then create the Tunnel:

   ```bash
   cloudflared tunnel login
   cloudflared tunnel create deerflow   # prints the tunnel id and credentials file
   ```

3. **Owner, AWS.** Run `bootstrap-iam.sh` again with the Cloudflare values:

   ```bash
   EXPECTED_ACCOUNT_ID=<account id> DAILY_CAP_USD=10 BUDGET_EMAIL=<address> \
     PUBLIC_HOSTNAME=<hostname> \
     ACCESS_TEAM=<team> ACCESS_AUD=<aud> TUNNEL_ID=<tunnel id> \
     TUNNEL_CREDENTIALS_FILE=<path to the credentials json> \
     bash deploy/aws/bootstrap-iam.sh
   ```

4. **Create the host.**

   ```bash
   bash deploy/aws/deploy.sh
   ```

   If the first creation fails, the stack stays in `ROLLBACK_COMPLETE`. Delete
   it before you try again. If it is denied, check these two permissions first.
   `policies/deploy.json` does not grant them, and whether CloudFormation needs
   them for this template is not verified: `ec2:AssociateIamInstanceProfile` and
   `ec2:DescribeLaunchTemplateVersions`.

5. **Create the admin account** through a port forward, before anything can reach
   the site from outside. Use the instance id that `deploy.sh` printed.

   ```bash
   aws ssm start-session --region us-east-1 \
     --target <instance id> --document-name AWS-StartPortForwardingSession \
     --parameters '{"portNumber":["2026"],"localPortNumber":["2026"]}'
   ```

   Open <http://localhost:2026/setup>, create the account, then close the session.
6. **Start the connector and check the host.** `reboot` records a marker file and
   the admin accounts, restarts the instance and compares them. It also requires
   that the connector starts by itself.

   ```bash
   bash deploy/aws/deploy.sh connector
   bash deploy/aws/accept.sh pre
   bash deploy/aws/accept.sh reboot
   ```

7. **Owner: test the spend cutoff.** This denies every model for a few minutes.

   ```bash
   bash deploy/aws/accept.sh breaker
   ```

8. **Test a restore.** `restore.sh` builds a second stack with no connector,
   verifies it and deletes it.

   ```bash
   bash deploy/aws/backup.sh            # prints a snapshot id
   bash deploy/aws/restore.sh <snapshot id>
   ```

   `restore.sh` removes only what it created, and refuses to start when a clone
   is already there. If your computer stopped during a test, or you ran it with
   `KEEP=1`, remove the clone:

   ```bash
   STACK=deerflow-restore CONFIRM=deerflow-restore bash deploy/aws/teardown.sh
   ```

   The second host costs money while it runs.

9. **Publish, only after steps 6 to 8 pass.**

   ```bash
   cloudflared tunnel route dns deerflow <hostname>
   bash deploy/aws/accept.sh public     # then do the browser steps it prints
   ```

If a check fails after step 9, delete the DNS record.

## Add a user

Self-registration is closed. The first admin is still created at `/setup` on an
empty database. After that, the owner adds users on the host, one address per
run. The command accepts only the `ALLOWED_EMAIL_DOMAIN` of `site.env`, creates a
regular user and never prints the password. A changed domain reaches the host with
the next deploy.

```bash
aws ssm start-session --region us-east-1 --target <instance id>
# then, in that session:
sudo docker exec -w /app/backend -e PYTHONPATH=. deer-flow-gateway \
  .venv/bin/python -m app.gateway.auth.create_user --email <name>@<domain>
```

Each run prints the name of a file that holds that user's temporary password. A
refused address changes nothing, and an address that already exists keeps its
password. Note the file names.

**Copy the files to your Mac.** In the same session on the host, serve them on
the loopback address:

```bash
sudo python3 /opt/deer-flow/deploy/aws/host/hand_over.py
```

In a second terminal on the Mac, forward the port:

```bash
aws ssm start-session --region us-east-1 \
  --target <instance id> --document-name AWS-StartPortForwardingSession \
  --parameters '{"portNumber":["8099"],"localPortNumber":["8099"]}'
```

In a third terminal, fetch each file. The script saves it under
`~/.deerflow-credentials`, readable only by you, and only then deletes the server
copy:

```bash
bash deploy/aws/fetch-credential.sh <file name>
```

Stop both sessions with Ctrl-C. The password is in no command output and no
server log. Give each user their password over a private channel, then delete
your copy. Do not use `cat` or `ssm send-command` on these files, because a
session log or the command history can store what they print. Volume snapshots
keep a file while it exists on the server.

At first sign-in the user must choose a new password. Until then the account can
do nothing else. A user can change their email only to an allowed domain.

## Company documents

Chats search and cite documents that sandboxes see read-only at `/mnt/knowledge`.
The host folder is `/var/lib/deerflow-knowledge`: one directory per release, and
a `live` link that names the current one. Setup points a missing or dangling
`live` at an empty release and never changes a valid one. A separate exporter,
not part of this repository, builds releases and ships them to the host. The
`company-knowledge` skill tells the model how to search and cite them. Set
`KNOWLEDGE_REPO` in `site.env` to the GitHub repository that holds the
documents, then update the site. Without it, citations have no link to a copy.

- **Refresh:** run the exporter's `refresh` command. No deploy or restart is
  needed. A new sandbox reads the new release, and a running one keeps its
  release until it is recreated.
- **Undo:** ship an earlier release with the exporter's `release` command, or
  take all documents off with its `remove` command. To remove the feature,
  revert the change that added it and update the site. The folder stays on the
  root disk.
- **Old releases stay** on the host until the exporter's `purge` command.
- **Web tools stay on.** The prompt and the skill tell the model not to put
  internal content into a search query or a URL. That is advice, not a block.

## Update

An update first plans the change, and refuses one that would replace the
instance. Then it refuses while a run is active, closes the site, takes a
snapshot and deploys `REF`. Set `DROP_RUNS=1` to lose the active runs instead.

Set `REF` in `site.env` to the new commit id, then:

```bash
bash deploy/aws/deploy.sh
bash deploy/aws/accept.sh host          # the site is still closed
bash deploy/aws/deploy.sh connector     # reopen
bash deploy/aws/accept.sh public
```

## Change the models of a running site

The new site config reads `/deerflow/model-arns`, which `bootstrap-iam.sh`
writes. Run the owner step first, then update.

| Step | Who | Action |
| --- | --- | --- |
| 1 | owner | Record the deployed commit: `git -C /opt/deer-flow rev-parse HEAD` on the host. Check that the new commit adds no database migration |
| 2 | owner | Close the connector or make sure nobody chats. Run `bootstrap-iam.sh` with the current `DAILY_CAP_USD` |
| 3 | deploy role | Set `REF` and run `bash deploy/aws/deploy.sh` |
| 4 | owner | `bash deploy/aws/accept.sh host`, then `bash deploy/aws/accept.sh breaker` |
| 5 | deploy role | `bash deploy/aws/deploy.sh connector`, then `accept.sh public` and a chat with each new model in the browser |
| 6 | owner | Run `bootstrap-iam.sh` with the new `DAILY_CAP_USD` if the cap changes |

To undo the application, set `REF` to the recorded commit, then run `deploy.sh`,
`accept.sh host` and `deploy.sh connector`. Do not use `deploy.sh rollback` for
this, because it discards what users wrote. The five-model meter and alarm stay
for good, so a role that may still call the models is still metered and cut off.
After the alarm has moved to the meter, never run `bootstrap-iam.sh` or
`breaker-reset.sh` from the previous commit: both restore an alarm that leaves
models out of the cap.

## Rollback

Set `REF` in `site.env` to the previous commit and name the snapshot that the update printed.

```bash
bash deploy/aws/deploy.sh rollback <snapshot id>
bash deploy/aws/accept.sh host
bash deploy/aws/deploy.sh connector
```

A second run with the same snapshot keeps the volume that the first one restored.
Set `FRESH=1` to restore the snapshot again.

**A rollback after the site reopened loses every write made since the
snapshot.** The replaced volume is kept with the tag
`deerflow-data=replaced-deerflow`. It costs money until the owner deletes it.

## Pause and resume

Pause stops the instance, and with it most of the monthly cost. It closes the
site first and refuses while a run is active (`DROP_RUNS=1` loses those runs).

```bash
bash deploy/aws/pause.sh            # close the site, stop the instance
bash deploy/aws/pause.sh resume     # start it and reopen
bash deploy/aws/accept.sh public    # confirm the login page from outside
```

`resume` waits for the instance, then confirms the metadata firewall unit and
rule. It starts the connector, which runs its start guard (mounted data volume,
admin account, Access token required) before the Tunnel opens. A connector that
an update left disabled stays disabled.

The instance is on-demand: the template sets no market option and buys no
reservation or Savings Plan. Its public IPv4 is auto-assigned, not an Elastic IP,
so stopping releases it and a start gets a new one. Nothing depends on the
address, because the Tunnel connects outward.

Estimates in us-east-1, per month:

| While paused | Cost |
| --- | --- |
| Data volume (100 GB) and root volume (30 GB), gp3 | $10.40 |
| Snapshots, depends on how much data changes | about $5 |
| Spend meter, which runs every minute | about $13 |
| Alarm and SSM parameters | under $1 |

A replaced volume from a rollback adds its own cost until you delete it. A
running `c7g.2xlarge` host costs about $232 a month before model calls, see
"Instance size" for `t4g.xlarge`.

## Spend limits and breaker reset

The config limits each Gateway process to a request and token rate, and caps the
tokens of one run. A Lambda function, `deerflow-meter`, prices the last 24 hours
of Bedrock token metrics every minute and publishes
`deerflow/EstimatedDailyDollars`. An alarm on that value calls a second function
that denies every model to the instance role. It also trips when the meter stops
publishing. The estimate lags by several minutes, so spend can pass the cap
before the cutoff. A model's whole day is priced at its long-context rate when
its largest requests of the day could have passed the limit, which is 100K input
tokens for Claude Haiku and 272K for the GPT models.

The meter costs about $13 a month. The monthly budget alert is
`118 + 30 x DAILY_CAP_USD` dollars.

Run one of cap change, `accept.sh breaker` and `breaker-reset.sh` at a time.
Nothing locks this.

To remove the cutoff, the owner runs:

```bash
bash deploy/aws/breaker-reset.sh
```

It refuses, and writes nothing, unless the alarm already watches the meter at
the stored cap. Only `bootstrap-iam.sh` replaces another alarm definition. The
reset re-arms the alarm, and removes the cutoff only when CloudWatch has
evaluated it again and
both the published estimate and an independent price of the last day are below
the cap. Otherwise the cutoff stays. If the reset stops, run it again.

To change the cap, run `bootstrap-iam.sh` with a new `DAILY_CAP_USD`. If a cap
change or `accept.sh breaker` stopped half way, run `bootstrap-iam.sh` with the
cap you want, then `breaker-reset.sh`.

Each trip adds its own policy, `deerflow-breaker-deny-<request id>`, to the role
`deerflow-instance`. The reset removes only the trips it listed. If the alarm
trips again during a reset, the new policy stays and the command fails.

### What bootstrap does about spend

`bootstrap-iam.sh` moves the alarm and widens the instance role only after the
meter has been shown to count. For a new meter build or profile set, it sends ten
paid calls and requires the meter's sums and dollars to match the usage that the
responses report. Then it requires a scheduled publication to match an
independent price. A rerun reads the recorded batch and pays nothing. If other
calls ran in the same minute, or a call showed no cache use, the script stops and
keeps the old alarm. `NEW_PROOF_BATCH=1` pays for another batch.

## Instance size

`INSTANCE_TYPE` applies when the stack is created. Later, only `resize` changes
the type, and an update keeps the type and the image of the running instance.

```bash
bash deploy/aws/deploy.sh resize c7g.2xlarge     # and back: resize t4g.xlarge
bash deploy/aws/accept.sh public                 # confirm the login page from outside
```

`resize` takes a few minutes, during which the site is closed. It refuses while a
run is active (`DROP_RUNS=1` loses those runs), and it refuses a type of another
architecture. It stops the connector and Docker, snapshots the data volume and
updates the stack with the previous template and parameters, so only the type
changes. It refuses a change set that could replace the instance for any other
reason. Before any update, the scripts set a stack policy that denies the
replacement and the deletion of the instance. It stops an update that
CloudFormation decides at execution would replace the instance. Then it confirms the metadata firewall, starts the connector through its
start guard and checks it. A connector that was closed before the resize stays
closed.

If the command fails after it closed the site, run
`bash deploy/aws/pause.sh resume`, or run the same `resize` again.

What AWS documents about a change of type:

- CloudFormation lists `InstanceType` as an update with
  [some interruption](https://docs.aws.amazon.com/AWSCloudFormation/latest/TemplateReference/aws-resource-ec2-instance.html),
  and says that restart or replacement depends on whether the types are
  compatible. A change set can therefore show `Conditional`.
- EC2 [keeps the attached root and data volumes](https://docs.aws.amazon.com/AWSEC2/latest/UserGuide/how-ec2-instance-stop-start-works.html)
  over a stop and start. The public IPv4 address changes.
- A replacement is what gives a resource a new physical id, so an update that
  does not replace keeps the instance id. The EC2 guide says this in so many
  words only for hibernation.

No resize has run on real AWS.

`t4g.xlarge` has 4 vCPU and 16 GB and costs about $98 a month on demand.
`c7g.2xlarge`, the template default, has 8 vCPU and 16 GB. `config.overlay.yaml`
sets `sandbox.replicas: 2`, which suits both for a few users: each sandbox may
use 2 CPUs and 2 GB. Keep one Gateway worker and the default subagent
concurrency. A `t4g` instance runs on CPU credits: long builds and busy
sandboxes are billed above its baseline. Neither size is load tested.

## Publish the code to a public fork

The design document stays private. Publish a fresh branch that holds only the
implementation commits, and check it before the push. The list holds one private
string per line, for example the account id and hostnames. Keep it outside the
repository.

```bash
PRIVATE_STRINGS=~/.deerflow-deploy/private-strings bash deploy/aws/check-publish.sh origin/main
```

## Teardown

```bash
CONFIRM=deerflow bash deploy/aws/teardown.sh
```

This takes a final snapshot, then deletes the stack and the data volume. It
deletes a volume only when a completed snapshot of that volume exists. When the
stack is already gone, it still snapshots and deletes the volume.
All snapshots stay and cost $0.05 per GB a month until you delete them: the final
one, and earlier daily, update and backup snapshots. A `replaced-` volume from a
rollback also stays. After a paused deployment, run `pause.sh resume` first,
because the final snapshot is taken through the host. The owner then removes the DNS record, the Tunnel, the Access
application and the resources that `bootstrap-iam.sh` created.
