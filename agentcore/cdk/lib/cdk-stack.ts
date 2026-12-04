import { execFileSync } from 'node:child_process';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, resolve } from 'node:path';
import { AgentCoreApplication, type AgentCoreApplicationProps } from '@aws/agentcore-cdk';
import {
  ArnFormat,
  CfnOutput,
  CfnResource,
  Duration,
  RemovalPolicy,
  SecretValue,
  Stack,
  type StackProps,
} from 'aws-cdk-lib';
import { CfnPolicy } from 'aws-cdk-lib/aws-bedrockagentcore';
import { PolicyStatement } from 'aws-cdk-lib/aws-iam';
import {
  Architecture,
  Code,
  FunctionUrlAuthType,
  Function as LambdaFunction,
  Runtime,
  RuntimeFamily,
} from 'aws-cdk-lib/aws-lambda';
import {
  CfnDelivery,
  CfnDeliveryDestination,
  CfnDeliverySource,
  LogGroup,
  RetentionDays,
} from 'aws-cdk-lib/aws-logs';
import { Secret } from 'aws-cdk-lib/aws-secretsmanager';
import type { Construct } from 'constructs';

// The welt-lambda.json asset of a Welt release.
interface WeltManifest {
  zip: string;
  runtime: string;
  architecture: string;
  handler: string;
}

interface AgentCoreStackProps extends StackProps {
  application: AgentCoreApplicationProps;
}

export class AgentCoreStack extends Stack {
  constructor(scope: Construct, id: string, props: AgentCoreStackProps) {
    super(scope, id, props);

    const app = new AgentCoreApplication(this, 'Application', props.application);
    const agent = app.runtime('welt_cost_assistant');
    const gateway = app.gateway('tools');
    const gatewayTargets = gateway.node
      .findAll()
      .filter(
        (child): child is CfnResource =>
          CfnResource.isCfnResource(child) &&
          child.cfnResourceType === 'AWS::BedrockAgentCore::GatewayTarget',
      );
    // The Gateway lets the agent list and call only these tools. Its policy engine denies
    // everything a policy does not permit. The policy names the agent's role and the
    // Gateway, so the stack creates it after the Gateway and its target instead of
    // declaring it in agentcore.json.
    // AWS MCP Server can add tools at any time, and the policy keeps them out until they
    // are listed in the statement. The statement lists the tools in the order of the AWS MCP
    // Server documentation, and get_presigned_url stays commented out because the agent has
    // no use for S3.
    const agentPrincipal = `arn:${this.partition}:sts::${this.account}:assumed-role/${agent.role.roleName}`;
    const agentToolsPolicy = new CfnPolicy(this, 'AgentToolsPolicy', {
      name: 'agent_cost_tools',
      description: "Lets the cost assistant agent use AWS MCP Server's knowledge and API tools.",
      policyEngineId: app.policyEngine('tools_access').policyEngineId,
      definition: {
        policy: {
          statement: [
            'permit(',
            `  principal == AgentCore::IamEntity::"${agentPrincipal}",`,
            '  action in [',
            '    AgentCore::Action::"awsmcp___aws___retrieve_skill",',
            '    AgentCore::Action::"awsmcp___aws___search_documentation",',
            '    AgentCore::Action::"awsmcp___aws___read_documentation",',
            '    AgentCore::Action::"awsmcp___aws___list_regions",',
            '    AgentCore::Action::"awsmcp___aws___get_regional_availability",',
            '    AgentCore::Action::"awsmcp___aws___run_script",',
            '    // AgentCore::Action::"awsmcp___aws___get_presigned_url",',
            '    AgentCore::Action::"awsmcp___aws___get_tasks"',
            '  ],',
            `  resource == AgentCore::Gateway::"${gateway.gatewayArn}"`,
            ');',
          ].join('\n'),
        },
      },
    });
    for (const target of gatewayTargets) {
      agentToolsPolicy.node.addDependency(target);
    }
    // The Gateway logs each tool call with its arguments and response, such as the script
    // the agent passed to run_script and the data it got back, but only once it has a log
    // destination.
    const gatewayLogs = new LogGroup(this, 'GatewayLogs', {
      logGroupName: `/aws/vendedlogs/bedrock-agentcore/gateway/${this.stackName}`,
      retention: RetentionDays.ONE_WEEK,
      removalPolicy: RemovalPolicy.DESTROY,
    });
    const gatewayLogSource = new CfnDeliverySource(this, 'GatewayLogSource', {
      name: `${this.stackName}-gateway`,
      resourceArn: gateway.gatewayArn,
      logType: 'APPLICATION_LOGS',
    });
    const gatewayLogDestination = new CfnDeliveryDestination(this, 'GatewayLogDestination', {
      name: `${this.stackName}-gateway`,
      destinationResourceArn: gatewayLogs.logGroupArn,
    });
    new CfnDelivery(this, 'GatewayLogDelivery', {
      deliverySourceName: gatewayLogSource.ref,
      deliveryDestinationArn: gatewayLogDestination.attrArn,
    });
    // Runtime reaches the agent from outside its container.
    agent.addEnvironmentVariable('HOST', '0.0.0.0');
    // The agent calls the model in the Runtime's Region unless MODEL_REGION is set at
    // deploy time. Without MODEL_ID, the agent uses its own default model.
    agent.addEnvironmentVariable('MODEL_REGION', process.env.MODEL_REGION || this.region);
    if (process.env.MODEL_ID) {
      agent.addEnvironmentVariable('MODEL_ID', process.env.MODEL_ID);
    }
    // AWS MCP Server calls AWS APIs with the Gateway's credentials, so the Gateway's role
    // holds the cost read actions. The condition limits them to calls that come through
    // AWS MCP Server, so the Gateway can't use them directly. The list covers the read
    // commands in AWS's aws-billing-and-cost-management skill, plus the reads Compute
    // Optimizer needs (from ComputeOptimizerReadOnlyAccess). The skill's write commands and
    // its CUR queries, which need Athena and S3 writes, stay out.
    const readActions = [
      'autoscaling:DescribeAutoScalingGroups',
      'autoscaling:DescribeAutoScalingInstances',
      'billing:GetBillingViewData',
      'billing:ListBillingViews',
      'budgets:ViewBudget',
      'ce:GetAnomalies',
      'ce:GetCostAndUsage',
      'ce:GetCostAndUsageWithResources',
      'ce:GetCostComparisonDrivers',
      'ce:GetCostForecast',
      'ce:GetDimensionValues',
      'ce:GetReservationCoverage',
      'ce:GetReservationPurchaseRecommendation',
      'ce:GetReservationUtilization',
      'ce:GetSavingsPlansCoverage',
      'ce:GetSavingsPlansPurchaseRecommendation',
      'ce:GetSavingsPlansUtilization',
      'ce:GetTags',
      'ce:GetUsageForecast',
      'compute-optimizer:GetAutoScalingGroupRecommendations',
      'compute-optimizer:GetEBSVolumeRecommendations',
      'compute-optimizer:GetEC2InstanceRecommendations',
      'compute-optimizer:GetECSServiceRecommendations',
      'compute-optimizer:GetEnrollmentStatus',
      'compute-optimizer:GetIdleRecommendations',
      'compute-optimizer:GetLambdaFunctionRecommendations',
      'compute-optimizer:GetRDSDatabaseRecommendations',
      'cost-optimization-hub:GetRecommendation',
      'cost-optimization-hub:ListRecommendationSummaries',
      'cost-optimization-hub:ListRecommendations',
      'ec2:DescribeAddresses',
      'ec2:DescribeInstances',
      'ec2:DescribeVolumes',
      'ec2:DescribeVpcEndpoints',
      'ecs:ListClusters',
      'ecs:ListServices',
      'freetier:GetAccountPlanState',
      'freetier:GetFreeTierUsage',
      'lambda:ListFunctions',
      'lambda:ListProvisionedConcurrencyConfigs',
      'logs:DescribeLogGroups',
      'pricing:DescribeServices',
      'pricing:GetAttributeValues',
      'pricing:GetProducts',
      'rds:DescribeDBClusters',
      'rds:DescribeDBInstances',
    ];
    gateway.addToPolicy(
      new PolicyStatement({
        actions: readActions,
        resources: ['*'],
        conditions: { StringEquals: { 'aws:CalledViaAWSMCP': 'aws-mcp.amazonaws.com' } },
      }),
    );
    // The agent tells the model which read actions it has, so the model doesn't try or
    // offer anything else.
    agent.addEnvironmentVariable('AWS_READ_ACTIONS', readActions.join(','));

    const deployDir = resolve(__dirname, '../../../../deploy');
    const functionName = `${this.stackName}-welt`;
    // The stack creates the secret with empty values. Welt reads it on a cold start, so
    // the Slack credentials stay out of the template and the function's environment.
    // CloudFormation names the secret after the first 27 characters of its logical ID,
    // so this construct ID, which fits within them, makes the secret easy to find in the
    // console without fixing a name.
    const slackSecret = new Secret(this, 'CostAssistantSlackSecret', {
      description: 'Slack credentials for Welt: SLACK_BOT_TOKEN and SLACK_SIGNING_SECRET.',
      secretObjectValue: {
        SLACK_BOT_TOKEN: SecretValue.unsafePlainText(''),
        SLACK_SIGNING_SECRET: SecretValue.unsafePlainText(''),
      },
      removalPolicy: RemovalPolicy.DESTROY,
    });
    // The Welt release names its ZIP and the runtime, architecture, and handler to run
    // it under, so the function follows them when Renovate raises the Welt version.
    // Synthesis copies the ZIP into cdk.out, so the download goes once the app exits.
    const weltDir = mkdtempSync(join(tmpdir(), 'welt-'));
    process.once('exit', () => rmSync(weltDir, { recursive: true, force: true }));
    const weltManifest: WeltManifest = JSON.parse(
      execFileSync(process.execPath, [resolve(deployDir, 'download-welt.mjs'), weltDir], {
        encoding: 'utf8',
        stdio: ['ignore', 'pipe', 'inherit'],
      }),
    );
    const welt = new LambdaFunction(this, 'Welt', {
      functionName,
      runtime: new Runtime(weltManifest.runtime, RuntimeFamily.PYTHON),
      architecture: Architecture.custom(weltManifest.architecture),
      handler: weltManifest.handler,
      code: Code.fromAsset(join(weltDir, weltManifest.zip)),
      memorySize: 512,
      timeout: Duration.minutes(15),
      retryAttempts: 0,
      logGroup: new LogGroup(this, 'WeltLogs', {
        logGroupName: `/aws/lambda/${functionName}`,
        retention: RetentionDays.ONE_WEEK,
        removalPolicy: RemovalPolicy.DESTROY,
      }),
      environment: {
        AGENT_ARN: agent.runtimeArn,
        SLACK_SECRET_ARN: slackSecret.secretArn,
      },
    });

    welt.addToRolePolicy(
      new PolicyStatement({
        actions: ['lambda:InvokeFunction'],
        resources: [
          this.formatArn({
            service: 'lambda',
            resource: 'function',
            resourceName: functionName,
            arnFormat: ArnFormat.COLON_RESOURCE_NAME,
          }),
        ],
      }),
    );
    welt.addToRolePolicy(
      new PolicyStatement({
        actions: [
          'bedrock-agentcore:InvokeAgentRuntime',
          'bedrock-agentcore:InvokeAgentRuntimeForUser',
        ],
        resources: [agent.runtimeArn, `${agent.runtimeArn}/runtime-endpoint/DEFAULT`],
      }),
    );

    const url = welt.addFunctionUrl({ authType: FunctionUrlAuthType.NONE });
    slackSecret.grantRead(welt);
    new CfnOutput(this, 'FunctionUrl', { value: url.url });
    new CfnOutput(this, 'SlackSecretName', { value: slackSecret.secretName });
    new CfnOutput(this, 'RuntimeLogGroup', {
      value: `/aws/bedrock-agentcore/runtimes/${agent.runtimeId}-DEFAULT`,
    });
  }
}
