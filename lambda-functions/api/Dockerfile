FROM public.ecr.aws/lambda/python:3.12

COPY api/requirements.txt ${LAMBDA_TASK_ROOT}/requirements.txt
RUN pip3 install --no-cache-dir -r ${LAMBDA_TASK_ROOT}/requirements.txt

COPY api/ ${LAMBDA_TASK_ROOT}/api/
COPY auth-login/ ${LAMBDA_TASK_ROOT}/auth-login/
COPY orders-api/ ${LAMBDA_TASK_ROOT}/orders-api/
COPY restaurants-api/ ${LAMBDA_TASK_ROOT}/restaurants-api/

CMD ["api.lambda_function.lambda_handler"]