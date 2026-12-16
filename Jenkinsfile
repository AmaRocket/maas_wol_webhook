pipeline {
    agent any

    environment {

        DOCKER_PASS = credentials('docker-hub-password')
        DOCKER_IMAGE = credentials('wol-docker-hub-image')
        DOCKER_SERVICE = "maas_wol_service"
        DOCKER_USER = credentials('docker-hub-username')
        LOG_FILE = "/var/log/docker_auto_update.log"
        SSH_USER = credentials('ssh_user')
        MAAS_USER = credentials('maas_user')
        MAAS_API_KEY = credentials('maas-api-key')
        MAAS_API_URL = credentials('maas_api_ip')
        REGION_CONTROLLER_IP = credentials('region-controller-ip')
        RACK_CONTROLLER_IP = credentials('rack-controller-ip')

    }

    stages {
        stage('Clone Repository') {
            steps {
                dir('/var/lib/jenkins/workspace/WOL/') {
                    script {
                        if (fileExists('.git')) {
                            sh 'git stash || true'
                            sh 'git pull origin main'
                        } else {
                            git branch: 'main', url: 'https://github.com/AmaRocket/maas_wol_webhook.git'
                        }
                    }
                }
            }
        }

        stage('Install Dependencies and Run Tests') {
            steps {
                dir('/var/lib/jenkins/workspace/WOL/') {
                    sh '''
                    sudo apt update
                    sudo apt install -y python3-pip python3-venv
                    python3 -m venv venv
                    . venv/bin/activate
                    pip install --upgrade pip
                    pip install -r requirements.txt

                    cd tests/
                    sudo chmod +x tests.py
                    python3 tests.py
                    '''
                }
            }
        }

        stage('Build and Push Docker Image') {
            steps {
                dir('/var/lib/jenkins/workspace/WOL/') {
                    script {
                        sh '''
                        echo "$DOCKER_PASS" | docker login -u "$DOCKER_USER" --password-stdin
                        docker build --no-cache -t $DOCKER_IMAGE:latest .
                        docker push $DOCKER_IMAGE:latest
                        echo $DOCKER_IMAGE was deployed.
                        '''
                    }
                }
            }
        }

        stage('Verify Docker Swarm Status') {
            steps {
                script {
                    sh 'docker info | grep Swarm'
                }
            }
        }

        stage('Remove Docker Swarm Service') {
            steps {
                script {
                    sh '''
                        echo "Updating Docker Swarm service..." | tee -a $LOG_FILE
                        echo "Removing the existing Docker Swarm service..." | tee -a $LOG_FILE
                        docker service rm $DOCKER_SERVICE || true
                        sleep 5
                        echo "Waiting for the port to be free..."
                        while netstat -tuln | grep -q ":8181 "; do
                            echo "Port 8181 still in use, waiting..."
                            sleep 2
                        done
                        echo "Port 8181 is now free, continuing..." | tee -a $LOG_FILE
                        '''
                }
            }
        }

        stage('Clean RACK_CONTROLLER images and containers via SSH') {
            steps {
                script {
                    sshagent(['rack_server_ssh_credentials']) {
                        sh """
                        ssh -o StrictHostKeyChecking=no \$SSH_USER@\${RACK_CONTROLLER_IP} '
                            set -e # Stop if anything goes wrong
                            echo Connection Successful!
                            docker container prune -f || true
                            docker image prune -af || true
                            echo Images and containers were cleaned!
                            '
                        """
                        echo "Checking if port 8181 is free..."
                            sh '''
                            PORT=8181
                            if netstat -tuln | grep -q ":$PORT "; then
                                echo "Port $PORT is already in use. Stopping process..."
                                fuser -k $PORT/tcp || true
                            fi
                            '''
                    }
                }
            }
        }


        stage('Clean REGION_CONTROLLER images and containers via SSH') {
            steps {
                script {
                    sshagent(['region_server_ssh_credentials']) {
                        sh """
                        ssh -o StrictHostKeyChecking=no \$SSH_USER@\${REGION_CONTROLLER_IP} '
                            set -e # Stop if anything goes wrong
                            echo Connection Successful!
                            docker container prune -f
                            docker image prune -af
                            echo Images and containers were cleaned!
                            '
                        """
                        echo "Checking if port 8181 is free..."
                            sh '''
                            PORT=8181
                            if netstat -tuln | grep -q ":$PORT "; then
                                echo "Port $PORT is already in use. Stopping process..."
                                fuser -k $PORT/tcp || true
                            fi
                            '''
                    }
                }
            }
        }

        stage('Start Docker Swarm Service') {
            steps {
                script {
                    sh '''
                        echo "Re-creating Docker Swarm service..." | tee -a $LOG_FILE
                        # Pass the MAAS API key as a Docker secret instead of a
                        # plain env var (env vars are readable via
                        # "docker service inspect" by anyone with node access).
                        # The per-build secret name makes rotation automatic:
                        # every deploy packages the current key from the
                        # Jenkins credential into a fresh secret.
                        SECRET_NAME="maas_api_key_${BUILD_NUMBER}"
                        printf '%s' "$MAAS_API_KEY" | docker secret create "$SECRET_NAME" -
                        docker service create \
                            --name $DOCKER_SERVICE \
                            --constraint 'node.labels.role == worker' \
                            --network host \
                            --secret source=${SECRET_NAME},target=maas_api_key \
                            -e MAAS_API_URL=$MAAS_API_URL \
                            --mount type=bind,source=/root/.ssh,target=/root/.ssh \
                            --restart-condition on-failure \
                            --replicas 2 \
                            $DOCKER_IMAGE:latest
                        # Remove secrets from previous builds. Secrets still
                        # referenced by draining tasks cannot be removed yet;
                        # those failures are ignored and cleaned up next run.
                        docker secret ls --format '{{.Name}}' | grep '^maas_api_key_' | grep -v "^${SECRET_NAME}$" | xargs -r docker secret rm || true
                        echo "Docker Swarm service recreated successfully." | tee -a $LOG_FILE
                        '''
                }
            }
        }

        stage('Clean Docker images') {
            steps {
                script {
                    // Only remove dangling (untagged) images. The previous
                    // "docker rmi $(docker images -q) -f" force-removed every
                    // image on the host, failed on images used by running
                    // containers (including the just-deployed service), and
                    // marked the pipeline FAILURE after a successful deploy.
                    sh 'docker image prune -f'
                    echo 'Dangling images cleaned.'
                }
            }
        }
    }

    post {
        success {
            echo 'Deployment and Swarm update completed successfully! '
        }
        failure {
            echo 'Deployment failed. Check logs for details.'
        }
    }
}

