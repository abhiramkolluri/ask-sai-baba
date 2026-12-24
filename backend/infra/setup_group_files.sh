#!/usr/bin/env bash
# Create the private bucket for study-group slides and let the app server use it.
# Safe to re-run. Then set FILES_S3_BUCKET on the environment (printed at the end).
#
#   infra/setup_group_files.sh <instance-role-name> [bucket]
#
# The role is the one behind the Beanstalk environment's instance profile:
#   aws elasticbeanstalk describe-configuration-settings --application-name ask-sai-baba \
#     --environment-name asv-prod --query "ConfigurationSettings[0].OptionSettings[?OptionName=='IamInstanceProfile'].Value"
set -euo pipefail
ROLE="${1:?instance role name required}"
REGION=us-east-1
BUCKET="${2:-ask-sai-vidya-group-files-$(aws sts get-caller-identity --query Account --output text)}"

aws iam get-role --role-name "$ROLE" > /dev/null
if ! aws s3api head-bucket --bucket "$BUCKET" 2> /dev/null; then
  aws s3api create-bucket --bucket "$BUCKET" --region "$REGION" > /dev/null
fi
aws s3api put-public-access-block --bucket "$BUCKET" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
# Browsers upload with PUT from these sites. Downloads are plain links.
aws s3api put-bucket-cors --bucket "$BUCKET" --cors-configuration '{"CORSRules":[{
  "AllowedOrigins":["https://asksaividya.com","http://localhost:3000"],
  "AllowedMethods":["PUT"],"AllowedHeaders":["content-type"],"MaxAgeSeconds":3600}]}'
aws iam put-role-policy --role-name "$ROLE" --policy-name asv-group-files --policy-document "{
  \"Version\":\"2012-10-17\",\"Statement\":[{\"Effect\":\"Allow\",
  \"Action\":[\"s3:GetObject\",\"s3:PutObject\",\"s3:DeleteObject\"],
  \"Resource\":\"arn:aws:s3:::$BUCKET/groups/*\"}]}"
echo "Ready. Set FILES_S3_BUCKET=$BUCKET on the Beanstalk environment."
