# DeerFlow on AWS

One EC2 host runs the production Compose stack. Cloudflare Access protects the
public hostname, and a Cloudflare Tunnel connects it to the host. The security
group has no inbound rules. Models run on Amazon Bedrock through application
inference profiles. Replace `<hostname>` below with your public hostname.

## Before you start

- An AWS account with access to the two Claude models on Bedrock, and a default
  VPC (or set `VPC_ID` and `SUBNET_ID`).
- A Cloudflare zone with Zero Trust enabled.
- On your computer: AWS CLI v2, the
  [Session Manager plugin](https://docs.aws.amazon.com/systems-manager/latest/userguide/session-manager-working-with-install-plugin.html),
  `curl`, `python3` and `cloudflared`.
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
REPO_URL=https://github.com/<owner>/<fork>.git   # the host clones this
REF=<full 40-character commit id>
```

Run the commands below from the repository root.

## Deploy

Owner steps need the owner identity, for example CloudShell or
`AWS_PROFILE=<owner profile>` in front of the command.

1. **Owner, AWS.** Review and run the one-time setup, for example in CloudShell:

   ```bash
   DAILY_CAP_USD=10 BUDGET_EMAIL=<address> bash deploy/aws/bootstrap-iam.sh
   ```

   Then activate the `app` cost allocation tag in Billing.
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
   DAILY_CAP_USD=10 BUDGET_EMAIL=<address> PUBLIC_HOSTNAME=<hostname> \
     ACCESS_TEAM=<team> ACCESS_AUD=<aud> TUNNEL_ID=<tunnel id> \
     TUNNEL_CREDENTIALS_FILE=<path to the credentials json> \
     bash deploy/aws/bootstrap-iam.sh
   ```

4. **Create the host.**

   ```bash
   bash deploy/aws/deploy.sh
   ```

   If the first creation fails, the stack stays in `ROLLBACK_COMPLETE`. Delete
   it before you try again.

5. **Create the admin account** through a port forward, before anything can reach
   the site from outside. Use the instance id that `deploy.sh` printed.

   ```bash
   aws ssm start-session --region us-east-1 \
     --target <instance id> --document-name AWS-StartPortForwardingSession \
     --parameters '{"portNumber":["2026"],"localPortNumber":["2026"]}'
   ```

   Open <http://localhost:2026/setup>, create the account, then close the session.
6. **Start the connector and check the host.** Then reboot the instance and run
   the checks again.

   ```bash
   bash deploy/aws/deploy.sh connector
   bash deploy/aws/accept.sh pre
   ```

7. **Owner: test the spend cutoff.** This denies both models for a few minutes.

   ```bash
   bash deploy/aws/accept.sh breaker
   ```

8. **Test a restore.** `restore.sh` builds a second stack with no connector,
   verifies it and deletes it.

   ```bash
   bash deploy/aws/backup.sh            # prints a snapshot id
   bash deploy/aws/restore.sh <snapshot id>
   ```

   If your computer stops during the test, delete the `deerflow-restore` stack
   and its volume by hand. The second host costs money while it runs.

9. **Publish, only after steps 6 to 8 pass.**

   ```bash
   cloudflared tunnel route dns deerflow <hostname>
   bash deploy/aws/accept.sh public     # then do the browser steps it prints
   ```

If a check fails after step 9, delete the DNS record.

## Update

An update closes the site, takes a snapshot and deploys `REF`. It refuses while a
run is active. Set `DROP_RUNS=1` to lose the active runs instead.

Set `REF` in `site.env` to the new commit id, then:

```bash
bash deploy/aws/deploy.sh
bash deploy/aws/accept.sh host          # the site is still closed
bash deploy/aws/deploy.sh connector     # reopen
bash deploy/aws/accept.sh public
```

## Rollback

Set `REF` in `site.env` to the previous commit and name the snapshot that the update printed.

```bash
bash deploy/aws/deploy.sh rollback <snapshot id>
bash deploy/aws/accept.sh host
bash deploy/aws/deploy.sh connector
```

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
| Alarm and SSM parameters | under $1 |

A replaced volume from a rollback adds its own cost until you delete it. A
running host costs about $232 a month before model calls.

## Spend limits and breaker reset

The config limits each Gateway process to a request and token rate, and caps the
tokens of one run. A CloudWatch alarm on the estimated daily model cost calls a
Lambda function that denies the two models to the instance role. The estimate
lags by several minutes, so spend can pass the cap before the cutoff.

To remove the cutoff, the owner runs:

```bash
bash deploy/aws/breaker-reset.sh
```

It also re-arms the alarm. If the cost of the current day is still above the cap,
the alarm trips again. To change the cap, run `bootstrap-iam.sh` with a new
`DAILY_CAP_USD`.

## Teardown

```bash
CONFIRM=deerflow bash deploy/aws/teardown.sh
```

This takes a final snapshot, then deletes the stack and the data volume.
All snapshots stay and cost $0.05 per GB a month until you delete them: the final
one, and earlier daily, update and backup snapshots. A `replaced-` volume from a
rollback also stays. After a paused deployment, run `pause.sh resume` first,
because the final snapshot is taken through the host. The owner then removes the DNS record, the Tunnel, the Access
application and the resources that `bootstrap-iam.sh` created.
