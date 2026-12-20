# Arquitectura de datos e IA para la detección de clientes jóvenes en riesgo de abandono

Material complementario del artículo. Contiene:
- `consultas/Consultas_agente.txt`: las 15 consultas usadas para evaluar al agente (cada una se ejecutó 3 veces).
- `agente/agent.py`: código del agente (Strands Agents + Claude Haiku 4.5 en Amazon Bedrock AgentCore). El prompt del sistema está en la variable `SYSTEM_PROMPT`.
- `agente/guardrail_update_v6.json`: configuración del guardrail usada en las mediciones.

Datos: Bank Customer Churn Dataset y Credit Card customers (Kaggle). No se incluyen en este repositorio; ver las referencias del artículo.
