def call(Map params) {
    sh """
        gcloud run jobs deploy ${JOB_NAME} \\
            --image ${ARTIFACT_HOST}/${PROJECT_ID}/${ARTIFACT_REPO}/${IMAGE}:${BUILD_NUMBER} \\
            --region ${REGION} \\
            --service-account=${SERVICE_ACCOUNT_EMAIL} \\
            --network=projects/${HOST_NETWORK_PROJECT}/global/networks/${HOST_VPC} \\
            --subnet=projects/${HOST_NETWORK_PROJECT}/regions/${REGION}/subnetworks/${SUBNET} \\
            --vpc-egress=all-traffic \\
            --tasks=1 \\
            --max-retries=1 \\
            --task-timeout=1800s \\
            --memory=2Gi \\
            --cpu=1 \\
            --set-env-vars=CONFIG_DIR=/app/config,OUTPUT_DIR=/tmp/output,LOG_LEVEL=INFO \\
            --quiet
    """
}
