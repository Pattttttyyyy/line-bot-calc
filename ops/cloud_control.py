"""Image-only cloud release. No Secret reads, DB queries, migrations or LINE calls."""
import copy,json,os,re,subprocess,sys,urllib.request,urllib.parse

class ControlError(RuntimeError):pass

def run(args):
    p=subprocess.run(args,capture_output=True,text=True)
    if p.returncode:
        detail=(p.stdout+p.stderr).lower()
        category='permission_denied' if any(x in detail for x in ('permission_denied','permission denied','does not have permission','403','denied:')) else 'not_found' if 'not found' in detail else 'command_failed'
        denied_permissions=[permission for permission in
                            ('iam.serviceaccounts.actas','run.jobs.update','run.jobs.get')
                            if permission in detail]
        raise ControlError(' '.join(args[:3])+': '+category+
                           (' ('+', '.join(denied_permissions)+')' if denied_permissions else ''))
    return p.stdout

class Control:
    def __init__(self,project,region,service,repository):
        for value in (project,region,service,repository):
            if not re.fullmatch('[a-z][a-z0-9-]{0,62}',value):raise ControlError('Invalid resource name')
        if region!='asia-east1' or service!='line-bot-calc':raise ControlError('Unexpected target')
        self.project=project;self.region=region;self.service=service;self.repository=repository
    def g(self,*args):return json.loads(run(['gcloud',*args,'--project='+self.project,'--format=json','--quiet']))
    def service_state(self):return self.g('run','services','describe',self.service,'--region='+self.region)
    @staticmethod
    def active(s):
        traffic=s['status'].get('traffic',[])
        full=[x.get('revisionName') for x in traffic if x.get('percent')==100]
        if len(full)!=1:raise ControlError('Expected one revision receiving 100% traffic')
        return full[0]
    @staticmethod
    def assert_limits(s):
        t=s['spec']['template'];a=t['metadata'].get('annotations',{})
        if t['spec']['containers'][0]['resources']['limits']!={'cpu':'1','memory':'512Mi'}:raise ControlError('Resource limits changed')
        service_min=s.get('metadata',{}).get('annotations',{}).get('run.googleapis.com/minScale','0')
        if service_min not in ('0','1'):raise ControlError('Service minimum exceeds approved limit')
        if a.get('autoscaling.knative.dev/minScale','0')!='0' or a.get('autoscaling.knative.dev/maxScale')!='1':raise ControlError('Scaling limits changed')
        if a.get('run.googleapis.com/cpu-throttling','true')!='true':raise ControlError('Billing mode changed')
        if a.get('run.googleapis.com/startup-cpu-boost','false')!='false':raise ControlError('Startup CPU boost changed')
    @staticmethod
    def template_without_image(s):
        spec=copy.deepcopy(s['spec']['template']['spec'])
        for c in spec['containers']:c.pop('image',None)
        return spec
    def health(self,s):
        url=s['status']['url']
        if not re.fullmatch(r'https://[a-z0-9-]+\.a\.run\.app',url):raise ControlError('Unexpected health URL')
        with urllib.request.urlopen(url+'/',timeout=45) as response:
            if response.status!=200:raise ControlError('Health check failed')
        return 200
    def snapshot(self):
        s=self.service_state();self.assert_limits(s)
        return dict(active_revision=self.active(s),latest_ready_revision=s['status']['latestReadyRevisionName'],
                    image=s['spec']['template']['spec']['containers'][0]['image'],health=self.health(s),
                    cpu=1,memory='512Mi',min_instances=int(s.get('metadata',{}).get('annotations',{}).get('run.googleapis.com/minScale','0')),max_instances=1)
    def keep_warm(self,expected):
        """User-approved service minimum only; no image/revision/traffic change."""
        if not re.fullmatch('line-bot-calc-[a-z0-9-]{1,49}',expected):
            raise ControlError('Expected current revision is required')
        old=self.service_state();self.assert_limits(old)
        if self.active(old)!=expected or old['status']['latestReadyRevisionName']!=expected:
            raise ControlError('Production version changed; warm setting stopped')
        before=copy.deepcopy(old['spec'])
        self.health(old)
        previous=old.get('metadata',{}).get('annotations',{}).get('run.googleapis.com/minScale','0')
        if previous!='1':
            run(['gcloud','run','services','update',self.service,'--project='+self.project,
                 '--region='+self.region,'--min=1','--quiet'])
        after=self.service_state();self.assert_limits(after)
        minimum=after.get('metadata',{}).get('annotations',{}).get('run.googleapis.com/minScale','0')
        if minimum!='1' or after['spec']!=before or self.active(after)!=expected or after['status']['latestReadyRevisionName']!=expected:
            raise ControlError('Warm setting verification failed')
        self.health(after)
        return dict(active_revision=expected,min_instances=1,max_instances=1,cpu=1,memory='512Mi',
                    billing='request-based',health=200,image_unchanged=True,traffic_unchanged=True,
                    previous_min_instances=int(previous))

    def diagnose(self):
        # A fixed incident window/target, never a caller-supplied filter/command.
        # Raw stdout/stderr is captured only in memory, never printed/artifacted.
        s=self.service_state()
        result=dict(active_revision=self.active(s),
                    container_concurrency=s['spec']['template']['spec'].get('containerConcurrency'),
                    request_timeout_seconds=s['spec']['template']['spec'].get('timeoutSeconds'),
                    window_start='2026-12-13T16:05:00Z',window_end='2026-12-13T16:15:00Z')
        query=('resource.type="cloud_run_revision" AND resource.labels.service_name="line-bot-calc" '
               'AND resource.labels.location="asia-east1" '
               'AND timestamp>="2026-12-13T16:05:00Z" AND timestamp<"2026-12-13T16:15:00Z"')
        location=os.getenv('GCP_LOG_VIEW_LOCATION') or 'global'
        if not re.fullmatch('[a-z][a-z0-9-]{0,62}',location):
            raise ControlError('Invalid log view location')
        view='projects/'+self.project+'/locations/'+location+'/buckets/_Default/views/line_bot_calc_latency'
        result['log_view']=view
        try:
            entries=self.g('logging','read',query,'--resource-names='+view,'--limit=500','--order=asc')
        except ControlError as exc:
            result['log_access']='permission_denied' if 'permission_denied' in str(exc) else 'unavailable'
            return result
        result.update(log_access='available',entry_count=len(entries),may_be_truncated=len(entries)==500,
                      timings=self.safe_timings(entries))
        return result
    @staticmethod
    def safe_timings(entries):
        safe=[]
        patterns=(r'BOT_APPLICATION_READY_MS [0-9]+',
                  r'GROUP_SALE_DB_MS connect [0-9]+ transaction [0-9]+',
                  r'GROUP_SALE_REPLY_MS line_api [0-9]+ total [0-9]+',
                  r'GROUP_SALE_EVENT_LAG_MS [0-9]+',
                  r'GROUP_SHEET_SYNC_MS [0-9]+ completed [0-9]+ failed (?:True|False)',
                  r'GROUP_SHEET_SYNC_BUSY',
                  r'EPLAY_FETCH_HTTP status=[1-5][0-9]{2} hop=[0-3] attempt=[1-3]',
                  r'EPLAY_FETCH_NETWORK kind=(?:URLError|TimeoutError|OSError|ConnectionResetError|RemoteDisconnected|IncompleteRead) hop=[0-3] attempt=[1-3]')
        for entry in entries:
            previous=len(safe)
            timestamp=entry.get('timestamp','')
            if not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+Z',timestamp):continue
            text=entry.get('textPayload','').strip()
            http=entry.get('httpRequest',{})
            latency=http.get('latency','')
            status=http.get('status')
            if re.fullmatch(r'[0-9]+(?:\.[0-9]+)?s',latency) and type(status) is int:
                # Classify only known application routes. Never export URLs,
                # query strings, headers, IPs or arbitrary request paths.
                try:path=urllib.parse.urlsplit(http.get('requestUrl','')).path
                except ValueError:path=''
                route='callback' if path=='/callback' else 'health' if path=='/' else 'other'
                record=dict(timestamp=timestamp,kind='http',seconds=float(latency[:-1]),status=status,route=route)
                received=entry.get('receiveTimestamp','')
                if re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9:.]+Z',received):record['received_at']=received
                safe.append(record)
            elif any(re.fullmatch(pattern,text) for pattern in patterns):
                safe.append(dict(timestamp=timestamp,kind='app_timing',timing=text))
            elif text.startswith('Starting new instance. Reason:'):
                reason=re.search(r'Reason: (AUTOSCALING|DEPLOYMENT_ROLLOUT|MANUAL_OR_CUSTOMER_MIN_INSTANCE)\b',text)
                safe.append(dict(timestamp=timestamp,kind='instance_start',reason=reason[1] if reason else 'other'))
            elif text.startswith('Default STARTUP TCP probe succeeded'):
                safe.append(dict(timestamp=timestamp,kind='startup_ready'))
            elif re.search(r'\[CRITICAL\] WORKER TIMEOUT\b',text):
                safe.append(dict(timestamp=timestamp,kind='runtime_fault',code='worker_timeout'))
            elif re.search(r'^(?:[a-zA-Z_][a-zA-Z0-9_]*\.)*(?:OperationalError|InterfaceError|ApiException|ConnectionError|ReadTimeout|TimeoutError|SSLError|TransportError|APIError|RefreshError|RuntimeError):',text):
                error_type=re.search(r'(OperationalError|InterfaceError|ApiException|ConnectionError|ReadTimeout|TimeoutError|SSLError|TransportError|APIError|RefreshError|RuntimeError):',text)[1]
                safe.append(dict(timestamp=timestamp,kind='runtime_fault',code=error_type))
            elif entry.get('severity') in ('ERROR','CRITICAL','ALERT','EMERGENCY'):
                safe.append(dict(timestamp=timestamp,kind='runtime_fault',code='unclassified'))
            if len(safe)>previous:
                revision=entry.get('resource',{}).get('labels',{}).get('revision_name','')
                if re.fullmatch(r'line-bot-calc-[a-z0-9-]{1,63}',revision):safe[-1]['revision']=revision
        return safe
    def report_state(self):
        return self.g('run','jobs','describe','line-bot-daily-report','--region='+self.region)
    @staticmethod
    def report_spec_without_image(job):
        spec=copy.deepcopy(job['spec'])
        containers=spec['template']['spec']['template']['spec']['containers']
        if len(containers)!=1:raise ControlError('Unexpected report container count')
        containers[0].pop('image',None)
        return spec
    def report_snapshot(self):
        job=self.report_state()
        self.report_spec_without_image(job)
        container=job['spec']['template']['spec']['template']['spec']['containers'][0]
        return dict(job='line-bot-daily-report',generation=job['metadata']['generation'],
                    image=container['image'],command=container.get('command',[]),
                    args=container.get('args',[]),
                    runtime_service_account=job['spec']['template']['spec']['template']['spec'].get('serviceAccountName',''),
                    can_act_as_runtime=self.report_can_act_as(job))
    @staticmethod
    def report_can_act_as(job):
        account=job['spec']['template']['spec']['template']['spec'].get('serviceAccountName','')
        if not re.fullmatch(r'[a-zA-Z0-9._-]+@[a-zA-Z0-9.-]+\.gserviceaccount\.com',account):
            raise ControlError('Unexpected report service account')
        token=run(['gcloud','auth','print-access-token']).strip()
        request=urllib.request.Request(
            'https://iam.googleapis.com/v1/projects/-/serviceAccounts/'+account+':testIamPermissions',
            data=json.dumps({'permissions':['iam.serviceAccounts.actAs']}).encode(),
            headers={'Authorization':'Bearer '+token,'Content-Type':'application/json'},
            method='POST')
        with urllib.request.urlopen(request,timeout=30) as response:
            return 'iam.serviceAccounts.actAs' in json.load(response).get('permissions',[])
    def deploy_report(self,sha,expected):
        if not re.fullmatch('[0-9a-f]{40}',sha):raise ControlError('Invalid source SHA')
        if not re.fullmatch('report-generation-[1-9][0-9]*',expected):
            raise ControlError('Expected report generation is required')
        old=self.report_state()
        if str(old['metadata']['generation'])!=expected.removeprefix('report-generation-'):
            raise ControlError('Report job changed before deployment')
        before=self.report_spec_without_image(old)
        container=old['spec']['template']['spec']['template']['spec']['containers'][0]
        if container.get('command')!=['python'] or container.get('args')!=['daily_report.py']:
            raise ControlError('Unexpected report entry point')
        host=self.region+'-docker.pkg.dev'
        tag=host+'/'+self.project+'/'+self.repository+'/line-bot:report-git-'+sha
        run(['gcloud','auth','configure-docker',host,'--quiet'])
        print('REPORT_PHASE image_build',flush=True)
        run(['docker','build','--label','org.opencontainers.image.revision='+sha,'--tag',tag,'.'])
        run(['docker','push',tag])
        digest=self.g('artifacts','docker','images','describe',tag)['image_summary']['digest']
        if not re.fullmatch('sha256:[0-9a-f]{64}',digest):raise ControlError('Invalid image digest')
        image=tag.split(':')[0]+'@'+digest
        current=self.report_state()
        if current['metadata']['generation']!=old['metadata']['generation'] or current['spec']!=old['spec']:
            raise ControlError('Report job changed during build')
        print('REPORT_PHASE updating_image',flush=True)
        run(['gcloud','run','jobs','update','line-bot-daily-report','--project='+self.project,
             '--region='+self.region,'--image='+image,'--quiet'])
        after=self.report_state()
        after_container=after['spec']['template']['spec']['template']['spec']['containers'][0]
        if self.report_spec_without_image(after)!=before or after_container['image']!=image:
            raise ControlError('Report job verification failed')
        if not any(c.get('type')=='Ready' and c.get('status')=='True'
                   for c in after.get('status',{}).get('conditions',[])):
            raise ControlError('Updated report job is not ready')
        return dict(job='line-bot-daily-report',generation=after['metadata']['generation'],
                    image=image,source_sha=sha,ready=True)
    def deploy(self,sha,expected,run_id):
        if not re.fullmatch('[0-9a-f]{40}',sha):raise ControlError('Invalid source SHA')
        if not re.fullmatch('[0-9]+-[0-9]+',run_id):raise ControlError('Invalid run ID')
        old=self.service_state();self.assert_limits(old)
        container=old['spec']['template']['spec']['containers'][0]
        if container.get('command') or container.get('args'):
            raise ControlError('Runtime entrypoint overrides image startup; deployment stopped')
        if self.active(old)!=expected or old['status']['latestReadyRevisionName']!=expected:
            raise ControlError('Production version changed; obtain a new approval')
        self.health(old)
        print('CLOUD_PHASE preflight_passed',flush=True)
        before=self.template_without_image(old)
        host=self.region+'-docker.pkg.dev'
        tag=host+'/'+self.project+'/'+self.repository+'/line-bot:git-'+sha
        run(['gcloud','auth','configure-docker',host,'--quiet'])
        print('CLOUD_PHASE image_build',flush=True)
        run(['docker','build','--label','org.opencontainers.image.revision='+sha,'--tag',tag,'.'])
        print('CLOUD_PHASE image_push',flush=True)
        run(['docker','push',tag])
        artifact=self.g('artifacts','docker','images','describe',tag)
        digest=artifact['image_summary']['digest']
        if not re.fullmatch('sha256:[0-9a-f]{64}',digest):raise ControlError('Invalid image digest')
        image=tag.split(':')[0]+'@'+digest
        # Fail if another maintainer changed settings while the build ran.
        now=self.service_state()
        if self.active(now)!=expected or self.template_without_image(now)!=before:
            raise ControlError('Production settings changed during build')
        suffix='gh-'+run_id;revision=self.service+'-'+suffix
        print('CLOUD_PHASE staging_revision',flush=True)
        run(['gcloud','run','deploy',self.service,'--project='+self.project,'--region='+self.region,
             '--image='+image,'--revision-suffix='+suffix,'--no-traffic','--quiet'])
        staged=self.service_state();self.assert_limits(staged)
        if self.active(staged)!=expected or staged['status'].get('latestCreatedRevisionName')!=revision:
            raise ControlError('Staging did not preserve previous traffic')
        ready=self.g('run','revisions','describe',revision,'--region='+self.region)
        if not any(x.get('type')=='Ready' and x.get('status')=='True' for x in ready.get('status',{}).get('conditions',[])):
            raise ControlError('New revision is not ready; traffic not switched')
        if self.template_without_image(staged)!=before:raise ControlError('Runtime configuration changed; traffic not switched')
        if staged['spec']['template']['spec']['containers'][0]['image']!=image:raise ControlError('Image mismatch')
        print('CLOUD_PHASE switching_traffic',flush=True)
        run(['gcloud','run','services','update-traffic',self.service,'--project='+self.project,
             '--region='+self.region,'--to-revisions='+revision+'=100','--quiet'])
        try:
            after=self.service_state();self.assert_limits(after)
            if self.active(after)!=revision or self.template_without_image(after)!=before:raise ControlError('Post-deploy mismatch')
            self.health(after)
        except Exception:
            run(['gcloud','run','services','update-traffic',self.service,'--project='+self.project,
                 '--region='+self.region,'--to-revisions='+expected+'=100','--quiet'])
            raise ControlError('Verification failed; previous traffic restored') from None
        return dict(active_revision=revision,image=image,source_sha=sha,health=200,previous_revision=expected,service_url=after['status']['url'])

def main():
    c=Control(os.environ['GCP_PROJECT'],os.environ.get('GCP_REGION','asia-east1'),
              os.environ.get('RUN_SERVICE','line-bot-calc'),os.environ.get('ARTIFACT_REPOSITORY','line-bot'))
    mode=sys.argv[1]
    if mode=='check':
        result=c.snapshot()
    elif mode=='keep-warm':
        result=c.keep_warm(os.environ['EXPECTED_REVISION'])
    elif mode=='diagnose':
        result=c.diagnose()
    elif mode=='deploy':
        result=c.deploy(os.environ['SOURCE_SHA'],os.environ['EXPECTED_REVISION'],os.environ['GITHUB_RUN_ID']+'-'+os.environ['GITHUB_RUN_ATTEMPT'])
    elif mode=='report-check':
        result=c.report_snapshot()
    elif mode=='report-deploy':
        result=c.deploy_report(os.environ['SOURCE_SHA'],os.environ['EXPECTED_REVISION'])
    else:
        result=None
    if result is None:raise ControlError('Unknown mode')
    safe=json.dumps(result,ensure_ascii=False,indent=2)
    print(safe)
    if os.environ.get('GITHUB_STEP_SUMMARY'):
        with open(os.environ['GITHUB_STEP_SUMMARY'],'a',encoding='utf-8') as f:f.write('```json\n'+safe+'\n```\n')

if __name__=='__main__':
    try:main()
    except ControlError as e:
        print('CLOUD_OPERATION_STOPPED',str(e))
        sys.exit(1)
    except Exception as e:
        print('CLOUD_OPERATION_STOPPED',type(e).__name__)
        sys.exit(1)
