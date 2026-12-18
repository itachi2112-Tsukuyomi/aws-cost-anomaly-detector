from datetime import date, timedelta

import boto3
from moto import mock_aws

from cost_anomaly.attribution import AttributionConfig, AwsEnricher, attribute
from cost_anomaly.detector import detect
from cost_anomaly.simulate import EC2, SAGEMAKER, SyntheticCostExplorer, generate

END = date(2026, 11, 30)


def anomalies(ce):
    from cost_anomaly.costs import daily_cost_by_service

    series, cur = daily_cost_by_service(ce, END - timedelta(days=30), END)
    return {a.series: a for a in detect(series, END, currency=cur)}


def test_resource_level_attribution_names_the_instance():
    ce = SyntheticCostExplorer(generate(END))
    found = anomalies(ce)
    assert set(found) == {EC2, SAGEMAKER}
    top = attribute(ce, found[EC2])
    assert top[0].key == "i-0f9e8d7c6b5a40099" and top[0].kind == "resource"
    assert top[0].share > 0.9
    assert len(top) == 1  # noise below 5% of the increase is not listed


def test_falls_back_to_name_tag_then_usage_type():
    ce = SyntheticCostExplorer(generate(END), resource_data=False)
    top = attribute(ce, anomalies(ce)[EC2])
    assert (top[0].kind, top[0].key) == ("tag Name", "gpu-experiment")

    ce = SyntheticCostExplorer(generate(END), resource_data=False, name_tags={})
    top = attribute(ce, anomalies(ce)[EC2])
    assert (top[0].kind, top[0].key) == ("usage type", "APS3-BoxUsage:g5.xlarge")


def test_respects_configured_groupings():
    ce = SyntheticCostExplorer(generate(END))
    top = attribute(ce, anomalies(ce)[EC2], AttributionConfig(group_bys=("USAGE_TYPE",)))
    assert top[0].kind == "usage type"
    assert "get_cost_and_usage_with_resources" not in ce.calls


@mock_aws
def test_enricher_reads_name_and_owner_tags():
    ec2 = boto3.client("ec2", region_name="ap-south-1")
    image = ec2.describe_images()["Images"][0]["ImageId"]
    inst = ec2.run_instances(
        ImageId=image,
        MinCount=1,
        MaxCount=1,
        InstanceType="g5.xlarge",
        TagSpecifications=[
            {"ResourceType": "instance", "Tags": [{"Key": "Name", "Value": "gpu-box"}, {"Key": "Owner", "Value": "ml-team"}]}
        ],
    )["Instances"][0]
    details = AwsEnricher(ec2=ec2)(inst["InstanceId"])
    assert details == {"name": "gpu-box", "owner": "ml-team", "type": "g5.xlarge", "state": "running"}
    assert AwsEnricher(ec2=ec2)("some-bucket") == {}
