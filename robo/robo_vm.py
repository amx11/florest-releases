"""Robô que cria a máquina GRATUITA da Oracle (Always Free, ARM A1) para o Florest Web.

Por que existe: a região de São Paulo vive sem vaga para A1 ("Out of host capacity"). Este script
tenta criar a máquina; a tarefa agendada "FlorestOracleRobo" o roda a cada 5 min até dar certo.
Quando a máquina existe, grava o IP em vm.json, avisa no histórico e apaga a própria tarefa.

Tamanhos, em ordem: 4 OCPU / 24 GB e, se não houver vaga, 2 OCPU / 12 GB na mesma volta. Em 2026 a
Oracle baixou o grátis do A1 para 2 OCPU / 12 GB em conta Free Tier; 4 / 24 segue grátis em conta
paga (Pay As You Go). Disco de 100 GB (o grátis vai até 200 GB). Rede liberando só 22, 80 e 443.
Histórico: ~/.forest/oracle/robo.log
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

import oci

AQUI = Path(__file__).resolve().parent
LOG = AQUI / 'robo.log'
VM_JSON = AQUI / 'vm.json'
TAREFA = 'FlorestOracleRobo'
NOME = 'florest-web'
# Tamanhos em ordem de preferência (decisão do dono, 08/12/2026: "vamos tentar também 2 e 12"). Contra
# a recuperação de máquina "ociosa" (CPU, rede E memória < 20% por 7 dias) o serviço `lastro` do
# docker-compose segura 25% da memória e ~22% da CPU, seja qual for o tamanho que sair.
TAMANHOS = ((4, 24), (2, 12))  # (OCPU, GB de memória)
DISCO_GB = 100
CHAVE_SSH = Path.home() / '.ssh' / 'forest_oracle.pub'
# No GitHub Actions (repositório público): o registro da execução é público — nada de OCID nele; ao
# conseguir, abre um aviso (issue, que vira e-mail para o dono) e desliga o próprio workflow.
NO_GITHUB = os.environ.get('ROBO_CI') == '1'
PORTAS = (22, 80, 443)


def registrar(texto: str) -> None:
    linha = f'{datetime.now():%Y-%m-%d %H:%M:%S}  {texto}'
    with LOG.open('a', encoding='utf-8') as f:
        f.write(linha + '\n')
    print(linha)


def achar(lista, nome):
    return next((x for x in lista if x.display_name == nome and getattr(x, 'lifecycle_state', '') not in
                 ('TERMINATED', 'TERMINATING', 'DELETED')), None)


def garantir_rede(vcn_cli, comp: str) -> str:
    """VCN + internet gateway + rota + regras (22/80/443) + sub-rede pública. Idempotente."""
    vcn = achar(vcn_cli.list_vcns(comp).data, 'florest-vcn')
    if not vcn:
        vcn = vcn_cli.create_vcn(oci.core.models.CreateVcnDetails(
            compartment_id=comp, display_name='florest-vcn', cidr_blocks=['10.0.0.0/16'], dns_label='florest')).data
        oci.wait_until(vcn_cli, vcn_cli.get_vcn(vcn.id), 'lifecycle_state', 'AVAILABLE')
        registrar('rede florest-vcn criada')
    igw = achar(vcn_cli.list_internet_gateways(comp, vcn_id=vcn.id).data, 'florest-igw')
    if not igw:
        igw = vcn_cli.create_internet_gateway(oci.core.models.CreateInternetGatewayDetails(
            compartment_id=comp, vcn_id=vcn.id, display_name='florest-igw', is_enabled=True)).data
        oci.wait_until(vcn_cli, vcn_cli.get_internet_gateway(igw.id), 'lifecycle_state', 'AVAILABLE')
    vcn_cli.update_route_table(vcn.default_route_table_id, oci.core.models.UpdateRouteTableDetails(route_rules=[
        oci.core.models.RouteRule(destination='0.0.0.0/0', destination_type='CIDR_BLOCK', network_entity_id=igw.id)]))
    entrada = [oci.core.models.IngressSecurityRule(protocol='6', source='0.0.0.0/0',
                                                   tcp_options=oci.core.models.TcpOptions(
                                                       destination_port_range=oci.core.models.PortRange(min=p, max=p)))
               for p in PORTAS]
    saida = [oci.core.models.EgressSecurityRule(protocol='all', destination='0.0.0.0/0')]
    vcn_cli.update_security_list(vcn.default_security_list_id, oci.core.models.UpdateSecurityListDetails(
        ingress_security_rules=entrada, egress_security_rules=saida))
    sub = achar(vcn_cli.list_subnets(comp, vcn_id=vcn.id).data, 'florest-publica')
    if not sub:
        sub = vcn_cli.create_subnet(oci.core.models.CreateSubnetDetails(
            compartment_id=comp, vcn_id=vcn.id, display_name='florest-publica', cidr_block='10.0.0.0/24',
            dns_label='publica', route_table_id=vcn.default_route_table_id,
            security_list_ids=[vcn.default_security_list_id])).data
        oci.wait_until(vcn_cli, vcn_cli.get_subnet(sub.id), 'lifecycle_state', 'AVAILABLE')
        registrar('sub-rede pública criada')
    return sub.id


def imagem_ubuntu(comp_cli, comp: str) -> str:
    imgs = comp_cli.list_images(comp, operating_system='Canonical Ubuntu', operating_system_version='24.04',
                                shape='VM.Standard.A1.Flex', sort_by='TIMECREATED', sort_order='DESC').data
    if not imgs:
        raise RuntimeError('nenhuma imagem Ubuntu 24.04 ARM encontrada')
    return imgs[0].id


def ip_publico(comp_cli, vcn_cli, comp: str, inst_id: str) -> str | None:
    for anexo in comp_cli.list_vnic_attachments(comp, instance_id=inst_id).data:
        vnic = vcn_cli.get_vnic(anexo.vnic_id).data
        if vnic.public_ip:
            return vnic.public_ip
    return None


def encerrar_robo(ip: str | None, ocpus: int, memoria_gb: int) -> None:
    """Conseguiu: o robô para de tentar (tarefa do Windows ou workflow do GitHub) e avisa."""
    if not NO_GITHUB:
        subprocess.run(['schtasks', '/Delete', '/TN', TAREFA, '/F'], capture_output=True)
        return
    corpo = (f'A máquina da Oracle ({ocpus} OCPU / {memoria_gb} GB, São Paulo) foi criada e está ligada.\n\n'
             f'IP: `{ip}`\n\nPróximo passo: ligar o PC e pedir ao Claude para publicar o Florest Web nela '
             f'(`infra/oracle/publicar.sh`). O robô foi desligado.')
    subprocess.run(['gh', 'issue', 'create', '--title', 'Máquina Oracle criada — publicar o Florest Web',
                    '--body', corpo], check=False)
    subprocess.run(['gh', 'workflow', 'disable', 'robo-oracle.yml'], check=False)


def main() -> int:
    cfg = oci.config.from_file()
    comp = cfg['tenancy']
    comp_cli, vcn_cli = oci.core.ComputeClient(cfg), oci.core.VirtualNetworkClient(cfg)
    ident = oci.identity.IdentityClient(cfg)

    existente = achar(comp_cli.list_instances(comp).data, NOME)
    if existente:
        ip = ip_publico(comp_cli, vcn_cli, comp, existente.id) if existente.lifecycle_state == 'RUNNING' else None
        if ip:
            VM_JSON.write_text(json.dumps({'id': existente.id, 'ip': ip, 'estado': existente.lifecycle_state},
                                          indent=1), encoding='utf-8')
            sc = existente.shape_config
            registrar(f'máquina já existe e está ligada: {ip} — robô encerrado')
            encerrar_robo(ip, int(sc.ocpus), int(sc.memory_in_gbs))
            return 0
        registrar(f'máquina existe, estado {existente.lifecycle_state}; confiro de novo na próxima volta')
        return 1

    sub = garantir_rede(vcn_cli, comp)
    img = imagem_ubuntu(comp_cli, comp)
    ads = [a.name for a in ident.list_availability_domains(comp).data]
    detalhes = dict(
        compartment_id=comp, display_name=NOME, shape='VM.Standard.A1.Flex',
        source_details=oci.core.models.InstanceSourceViaImageDetails(image_id=img, boot_volume_size_in_gbs=DISCO_GB),
        create_vnic_details=oci.core.models.CreateVnicDetails(subnet_id=sub, assign_public_ip=True),
        metadata={'ssh_authorized_keys': CHAVE_SSH.read_text(encoding='utf-8').strip()},
    )
    for ad in ads:
        for ocpus, memoria_gb in TAMANHOS:
            tam = f'{ocpus} OCPU/{memoria_gb} GB'
            forma = oci.core.models.LaunchInstanceShapeConfigDetails(ocpus=ocpus, memory_in_gbs=memoria_gb)
            try:
                inst = comp_cli.launch_instance(oci.core.models.LaunchInstanceDetails(
                    availability_domain=ad, shape_config=forma, **detalhes)).data
            except oci.exceptions.ServiceError as e:
                if e.status in (500, 429) or 'capacity' in str(e.message).lower():
                    registrar(f'sem vaga para {tam} em {ad} ({e.status} {e.code})')
                    continue
                if e.code == 'LimitExceeded':  # conta Free Tier: 4/24 passa do limite grátis
                    registrar(f'{tam} acima do limite da conta em {ad}: tento o próximo tamanho')
                    continue
                registrar(f'ERRO ao criar {tam} em {ad}: {e.status} {e.code}' + ('' if NO_GITHUB else f' {e.message}'))
                return 3
            registrar(f'MÁQUINA CRIADA ({tam}) em {ad}' + ('' if NO_GITHUB else f': {inst.id}') + ' — esperando ligar')
            for _ in range(60):
                time.sleep(10)
                estado = comp_cli.get_instance(inst.id).data.lifecycle_state
                if estado == 'RUNNING':
                    break
            ip = ip_publico(comp_cli, vcn_cli, comp, inst.id)
            VM_JSON.write_text(json.dumps({'id': inst.id, 'ip': ip, 'ad': ad, 'ocpus': ocpus,
                                           'memoria_gb': memoria_gb}, indent=1), encoding='utf-8')
            registrar(f'máquina ligada, IP {ip} — robô encerrado')
            encerrar_robo(ip, ocpus, memoria_gb)
            return 0
    registrar('sem vaga em nenhum tamanho: tento de novo em 5 min')
    return 2


if __name__ == '__main__':
    try:
        sys.exit(main())
    except Exception as e:  # noqa: BLE001 — a tarefa roda sem janela: o motivo tem que ir para o histórico
        registrar(f'ERRO inesperado: {type(e).__name__}' + ('' if NO_GITHUB else f': {e}'))
        sys.exit(4)
